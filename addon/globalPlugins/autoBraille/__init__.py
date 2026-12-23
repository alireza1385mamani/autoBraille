# coding: utf-8
"""Auto Braille: Universal Multi-Script In-Line Braille Translation and Perkins Input for NVDA.

Automatically detects language scripts (Arabic/Persian, Cyrillic, Hebrew, Greek,
Indic/South Asian, East Asian CJK, Southeast Asian, African, Caucasian, and Latin)
within any text and dynamically translates each segment with its respective Liblouis
braille table across every braille display supported by NVDA.

Also provides bi-directional Perkins braille input auto-switching, keeping the braille
keyboard language in sync with the active Windows keyboard layout in real time.
"""

from __future__ import annotations

import os
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Tuple

import addonHandler
import api
import braille
import brailleInput
import brailleTables
import config
import globalPluginHandler
try:
	import globalVars
except ImportError:
	globalVars = None
import gui
from gui.settingsDialogs import SettingsPanel
from logHandler import log
import louisHelper
from scriptHandler import script
import ui
import wx

from . import input_sync
from .language_dialogs import (
	AddTableDialog,
	EditTableDialog,
	AddLanguageDialog,
	EditLanguageDialog,
	AutoDetectWizardDialog,
	CustomDictionaryDialog,
)
from . import scripts_data
from . import segmenter
from . import translator

addonHandler.initTranslation()


def _is_emoji_base(character: str) -> bool:
	codepoint = ord(character)
	if 0x1F3FB <= codepoint <= 0x1F3FF:
		return False
	return (
		0x1F000 <= codepoint <= 0x1FAFF
		or 0x2600 <= codepoint <= 0x27FF
		or 0x1F1E6 <= codepoint <= 0x1F1FF
		or codepoint
		in {
			0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139,
			0x2194, 0x2195, 0x2196, 0x2197, 0x2198, 0x2199,
			0x21A9, 0x21AA, 0x231A, 0x231B, 0x2328, 0x23CF,
			0x23E9, 0x23EA, 0x23EB, 0x23EC, 0x23ED, 0x23EE,
			0x23EF, 0x23F0, 0x23F1, 0x23F2, 0x23F3, 0x23F8,
			0x23F9, 0x23FA, 0x24C2, 0x25AA, 0x25AB, 0x25B6,
			0x25C0, 0x25FB, 0x25FC, 0x25FD, 0x25FE,
			0x2934, 0x2935, 0x2B05, 0x2B06, 0x2B07, 0x2B1B,
			0x2B1C, 0x2B50, 0x2B55, 0x3030, 0x303D, 0x3297,
			0x3299,
		}
	)


def _emoji_sequence_end(text: str, start: int) -> Optional[int]:
	"""Return the end of one emoji presentation sequence, if one starts here."""
	character = text[start]
	if character in "#*0123456789":
		end = start + 1
		if end < len(text) and text[end] == "\ufe0f":
			end += 1
		return end + 1 if end < len(text) and text[end] == "\u20e3" else None

	codepoint = ord(character)
	if 0x1F1E6 <= codepoint <= 0x1F1FF:
		if start + 1 < len(text) and 0x1F1E6 <= ord(text[start + 1]) <= 0x1F1FF:
			return start + 2
		return None
	if not _is_emoji_base(character):
		return None

	end = start + 1

	def consume_emoji_modifiers(position: int) -> int:
		while position < len(text) and text[position] in ("\ufe0e", "\ufe0f"):
			position += 1
		if position < len(text) and 0x1F3FB <= ord(text[position]) <= 0x1F3FF:
			position += 1
		if position < len(text) and text[position] == "\u20e3":
			position += 1
		while position < len(text) and 0xE0020 <= ord(text[position]) <= 0xE007E:
			position += 1
		if position < len(text) and text[position] == "\U000E007F":
			position += 1
		return position

	end = consume_emoji_modifiers(end)
	while end + 1 < len(text) and text[end] == "\u200d" and _is_emoji_base(text[end + 1]):
		end = consume_emoji_modifiers(end + 2)
	return end


def _describe_emoji_sequence(
	sequence: str,
	locale: str,
	process_symbol: Callable[[str, str], str],
) -> str:
	description = process_symbol(locale, sequence)
	if description and description != sequence:
		return description

	if sequence.endswith("\u20e3") and sequence[0] in "#*0123456789":
		key = process_symbol(locale, sequence[0])
		if not key or key == sequence[0]:
			key = unicodedata.name(sequence[0], sequence[0]).lower().replace("_", " ")
		return f"{key} keycap"

	codepoints = [ord(character) for character in sequence]
	if len(codepoints) == 2 and all(0x1F1E6 <= codepoint <= 0x1F1FF for codepoint in codepoints):
		country_code = "".join(chr(ord("a") + codepoint - 0x1F1E6) for codepoint in codepoints)
		return f"flag {country_code}"

	descriptions: List[str] = []
	skin_tone_names = (
		"light skin tone",
		"medium-light skin tone",
		"medium skin tone",
		"medium-dark skin tone",
		"dark skin tone",
	)
	for character in sequence:
		codepoint = ord(character)
		if character in ("\ufe0e", "\ufe0f", "\u200d", "\u20e3") or 0xE0020 <= codepoint <= 0xE007F:
			continue
		if 0x1F3FB <= codepoint <= 0x1F3FF:
			descriptions.append(skin_tone_names[codepoint - 0x1F3FB])
			continue
		if 0x1F1E6 <= codepoint <= 0x1F1FF:
			continue
		part = process_symbol(locale, character)
		if not part or part == character:
			part = unicodedata.name(character, "").lower().replace("_", " ")
		if part:
			descriptions.append(part)
	if descriptions:
		return ", ".join(descriptions)
	return sequence


class _EmojiDescriptionOffsetConverter:
	"""Replace named emoji with NVDA CLDR descriptions while preserving text offsets."""

	def __init__(self, text: str, locale: str) -> None:
		import characterProcessing

		self.decoded = text
		self._str_to_encoded: List[int] = []
		self._encoded_to_str: List[int] = []
		encoded_parts: List[str] = []
		encoded_length = 0
		index = 0
		while index < len(text):
			sequence_end = _emoji_sequence_end(text, index)
			if sequence_end is None:
				self._str_to_encoded.append(encoded_length)
				encoded_parts.append(text[index])
				self._encoded_to_str.append(index)
				encoded_length += 1
				index += 1
				continue

			sequence = text[index:sequence_end]
			replacement = _describe_emoji_sequence(
				sequence,
				locale,
				characterProcessing.processSpeechSymbol,
			)
			if replacement == sequence:
				replacement = sequence
				for source_index in range(index, sequence_end):
					self._str_to_encoded.append(encoded_length + source_index - index)
					self._encoded_to_str.append(source_index)
				encoded_parts.append(replacement)
				encoded_length += len(replacement)
				index = sequence_end
				continue

			if index > 0 and unicodedata.category(text[index - 1])[0] in ("L", "N", "S"):
				replacement = f" {replacement}"
			if sequence_end < len(text) and unicodedata.category(text[sequence_end])[0] in ("L", "N", "S"):
				replacement = f"{replacement} "
			for _ in range(index, sequence_end):
				self._str_to_encoded.append(encoded_length)
			encoded_parts.append(replacement)
			self._encoded_to_str.extend([index] * len(replacement))
			encoded_length += len(replacement)
			index = sequence_end
		self.encoded = "".join(encoded_parts)

	@property
	def encodedStringLength(self) -> int:
		return len(self.encoded)

	def strToEncodedOffsets(self, index: int) -> int:
		if index == len(self.decoded):
			return self.encodedStringLength
		return self._str_to_encoded[index]

	def encodedToStrOffsets(self, index: int) -> int:
		return self._encoded_to_str[index]


# Build comprehensive confspec dynamically from scripts_data
confspec: Dict[str, str] = {
	# General & Primary
	"enabled": "boolean(default=True)",
	"primaryLanguage": "string(default=auto)",
	"primaryTable": "string(default=auto)",
	"autoSyncInputTable": "boolean(default=True)",
	"primaryInputTable": "string(default=auto)",
	"activePrimaryTables": "string(default=auto)",
	"activeTables": "string(default=fa-ir-g1.utb)",
	"activeLanguages": "string(default=arabic_persian)",
	"tactileMarker": "string(default=none)",
	"honorDocumentLang": "boolean(default=True)",
	"grade2BoundaryGuard": "boolean(default=True)",
	"detectLatinSubLanguages": "boolean(default=True)",
	"detectMath": "boolean(default=True)",
	"mathTable": "string(default=en-ueb-math.ctb)",
	"statusCellLanguage": "string(default=none)",
	"customDictionary": "string(default=\"\")",
	# Legacy keys for backward compatibility with existing configs
	"enableArabicPersian": "boolean(default=True)",
	"tableArabicPersian": "string(default=fa-ir-g1.utb)",
	"enableArabicPersianInput": "boolean(default=True)",
	"inputTableArabicPersian": "string(default=fa-ir-g1.utb)",
	"enableCyrillic": "boolean(default=True)",
	"tableCyrillic": "string(default=ru-litbrl.ctb)",
	"enableCyrillicInput": "boolean(default=True)",
	"inputTableCyrillic": "string(default=ru-litbrl.ctb)",
	"enableHebrew": "boolean(default=True)",
	"tableHebrew": "string(default=he-IL.utb)",
	"enableHebrewInput": "boolean(default=True)",
	"inputTableHebrew": "string(default=he-IL.utb)",
	"enableGreek": "boolean(default=True)",
	"tableGreek": "string(default=el.ctb)",
	"enableGreekInput": "boolean(default=True)",
	"inputTableGreek": "string(default=el.ctb)",
	"enableDevanagari": "boolean(default=True)",
	"tableDevanagari": "string(default=hi-in-g1.utb)",
	"enableDevanagariInput": "boolean(default=True)",
	"inputTableDevanagari": "string(default=hi-in-g1.utb)",
}

for s in scripts_data.SCRIPTS:
	if s.id != "latin":
		confspec[f"enable_{s.id}"] = f"boolean(default={s.default_enabled})"
		confspec[f"table_{s.id}"] = f"string(default={s.default_output_table})"
		confspec[f"enable_input_{s.id}"] = "boolean(default=True)"
		confspec[f"input_table_{s.id}"] = f"string(default={s.default_input_table})"

config.conf.spec["autoBraille"] = confspec


class AutoBrailleSettingsPanel(SettingsPanel):
	"""Streamlined Settings panel for Auto Braille with Active Languages List."""

	# Translators: Title of the Auto Braille settings panel
	title = _("Auto Braille")

	def makeSettings(self, settingsSizer: wx.Sizer) -> None:
		cfg = config.conf.get("autoBraille", {})
		self.available_output_tables = [t for t in brailleTables.listTables() if t.output]
		self.available_input_tables = [t for t in brailleTables.listTables() if t.input]

		# Table display name lookup cache
		self.tbl_names: Dict[str, str] = {
			t.fileName: t.displayName for t in brailleTables.listTables()
		}

		sHelper = gui.guiHelper.BoxSizerHelper(self, sizer=settingsSizer)

		# =============================================================
		# 1. Master Switches & Primary / Latin Language
		# =============================================================
		# Translators: Checkbox label to enable or disable automatic multi-language braille output translation
		self.enabledCheckbox = sHelper.addItem(
			wx.CheckBox(
				self,
				label=_("Enable &automatic multi-language braille output translation"),
			)
		)
		self.enabledCheckbox.SetValue(cfg.get("enabled", True))

		# Translators: Checkbox label to automatically synchronize Perkins braille keyboard input with active Windows layout
		self.autoSyncInputCb = sHelper.addItem(
			wx.CheckBox(
				self,
				label=_("Automatically &sync Perkins braille input with active Windows keyboard layout"),
			)
		)
		self.autoSyncInputCb.SetValue(cfg.get("autoSyncInputTable", True))

		# Translators: Checkbox label to honor document language tags in web and office documents
		self.honorDocLangCb = sHelper.addItem(
			wx.CheckBox(
				self,
				label=_("Honor &document language tags in web and office documents (e.g. HTML, Word)"),
			)
		)
		self.honorDocLangCb.SetValue(cfg.get("honorDocumentLang", True))

		# Translators: Checkbox label to enable Grade 2 contracted braille boundary guarding
		self.grade2GuardCb = sHelper.addItem(
			wx.CheckBox(
				self,
				label=_("&Protect isolated letters and code identifiers in Contracted Braille (Grade 2)"),
			)
		)
		self.grade2GuardCb.SetValue(cfg.get("grade2BoundaryGuard", True))

		# Translators: Checkbox label to automatically detect European language diacritics in Latin text
		self.detectLatinSubLanguagesCb = sHelper.addItem(
			wx.CheckBox(
				self,
				label=_(
					"Automatically detect &European language diacritics in Latin text (e.g. German, French, Spanish, Turkish)"
				),
			)
		)
		self.detectLatinSubLanguagesCb.SetValue(cfg.get("detectLatinSubLanguages", True))

		# Translators: Checkbox label to automatically detect Math and STEM formulas
		self.detectMathCb = sHelper.addItem(
			wx.CheckBox(
				self,
				label=_("Automatically detect &Math and STEM formulas (e.g. LaTeX, equations)"),
			)
		)
		self.detectMathCb.SetValue(cfg.get("detectMath", True))

		self.tactileMarkerOptions = [
			# Translators: Option for no tactile indicator at language transitions
			("none", _("None")),
			# Translators: Option to raise Dot 8 under first cell of language change
			("dot8_first", _("Dot 8 under first cell of language change")),
			# Translators: Option to raise Dot 7 under first cell of language change
			("dot7_first", _("Dot 7 under first cell of language change")),
			# Translators: Option to underline secondary language cells with Dots 7 and 8
			("dots78_secondary", _("Dots 7 and 8 underline under secondary language cells")),
		]
		# Translators: Label for tactile indicator dropdown selection
		self.tactileMarkerChoice = sHelper.addLabeledControl(
			_("&Tactile indicator for language boundaries:"),
			wx.Choice,
			choices=[opt[1] for opt in self.tactileMarkerOptions],
		)
		cur_marker = cfg.get("tactileMarker", "none")
		marker_idx = 0
		for idx, (m_id, opt_label) in enumerate(self.tactileMarkerOptions):
			if m_id == cur_marker:
				marker_idx = idx
				break
		self.tactileMarkerChoice.SetSelection(marker_idx)

		# Hardware Status Cell Language Indicator
		self.statusCellOptions = [
			# Translators: Option to disable language indicator in hardware status cells
			("none", _("Disabled")),
			# Translators: Option to show active language at cursor in status cells
			("current", _("Current language at cursor")),
			# Translators: Option to show primary braille language in status cells
			("primary", _("Primary braille language")),
		]
		# Translators: Label for hardware status cell language indicator selection
		self.statusCellChoice = sHelper.addLabeledControl(
			_("Hardware &status cell language indicator:"),
			wx.Choice,
			choices=[opt[1] for opt in self.statusCellOptions],
		)
		cur_sc = cfg.get("statusCellLanguage", "none")
		sc_idx = 0
		for idx, (sc_id, opt_lbl) in enumerate(self.statusCellOptions):
			if sc_id == cur_sc:
				sc_idx = idx
				break
		self.statusCellChoice.SetSelection(sc_idx)

		# Math Braille Table
		self.sorted_output_tables = sorted(self.available_output_tables, key=lambda t: t.displayName.lower())
		self.sorted_input_tables = sorted(self.available_input_tables, key=lambda t: t.displayName.lower())
		self.math_tables = [
			t for t in self.sorted_output_tables
			if "math" in t.fileName.lower() or "nemeth" in t.fileName.lower()
		]
		if not self.math_tables:
			self.math_tables = list(self.sorted_output_tables)
		math_choices = [t.displayName for t in self.math_tables]
		# Translators: Label for Math braille table selection
		self.mathTableChoice = sHelper.addLabeledControl(
			_("&Math braille table:"), wx.Choice, choices=math_choices
		)
		cur_math = cfg.get("mathTable", "en-ueb-math.ctb")
		math_sel = 0
		for idx, t in enumerate(self.math_tables):
			if t.fileName == cur_math:
				math_sel = idx
				break
		self.mathTableChoice.SetSelection(math_sel)

		# =============================================================
		# 2. Active Primary Braille Tables List
		# =============================================================
		sHelper.addItem(wx.StaticLine(self))
		# Translators: Section heading for the active primary braille tables list
		sHelper.addItem(
			wx.StaticText(self, label=_("&Active Primary Braille Tables:"))
		)

		self.primaryTablesList = wx.ListBox(self, style=wx.LB_SINGLE)
		sHelper.addItem(self.primaryTablesList)
		self.primaryTablesList.Bind(wx.EVT_LISTBOX_DCLICK, self.onConfigurePrimaryTable)
		self.primaryTablesList.Bind(wx.EVT_CHAR_HOOK, self.onPrimaryListKey)

		# Load active primary tables from config
		self.primary_active_items: List[Dict[str, str]] = []
		raw_prim_tables = cfg.get("activePrimaryTables")
		if raw_prim_tables:
			if isinstance(raw_prim_tables, str):
				p_files = [t.strip() for t in raw_prim_tables.split(",") if t.strip()]
			else:
				p_files = list(raw_prim_tables)
		else:
			legacy_prim = cfg.get("primaryTable", "auto")
			p_files = [legacy_prim] if legacy_prim else ["auto"]

		for tbl in p_files:
			if tbl == "auto":
				inp_tbl = cfg.get("primaryInputTable", "auto")
			else:
				inp_tbl = cfg.get(f"inputTable_{tbl}")
				if not inp_tbl or inp_tbl == "auto":
					if tbl == cfg.get("primaryTable"):
						inp_tbl = cfg.get("primaryInputTable", "auto")
					if not inp_tbl or inp_tbl == "auto":
						s_info = scripts_data.resolve_table_to_script(tbl)
						inp_tbl = s_info.default_input_table if s_info else tbl
			self.primary_active_items.append({
				"out_table": tbl,
				"inp_table": inp_tbl,
			})
		if not self.primary_active_items:
			self.primary_active_items.append({"out_table": "auto", "inp_table": "auto"})

		self.refreshPrimaryTablesList()

		# Action buttons for Primary Braille Tables
		prim_btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
		# Translators: Button to add a new primary braille table
		self.addPrimaryButton = wx.Button(self, label=_("Add &Primary Table..."))
		self.addPrimaryButton.Bind(wx.EVT_BUTTON, self.onAddPrimaryTable)
		prim_btn_sizer.Add(self.addPrimaryButton, 0, wx.RIGHT, 5)

		# Translators: Button to configure the selected primary braille table
		self.editPrimaryButton = wx.Button(self, label=_("Configure P&rimary Table..."))
		self.editPrimaryButton.Bind(wx.EVT_BUTTON, self.onConfigurePrimaryTable)
		prim_btn_sizer.Add(self.editPrimaryButton, 0, wx.RIGHT, 5)

		# Translators: Button to remove the selected primary braille table
		self.removePrimaryButton = wx.Button(self, label=_("Re&move Primary Table"))
		self.removePrimaryButton.Bind(wx.EVT_BUTTON, self.onRemovePrimaryTable)
		prim_btn_sizer.Add(self.removePrimaryButton, 0, wx.RIGHT, 5)

		# Translators: Button to reset primary tables to automatic
		self.resetPrimaryButton = wx.Button(self, label=_("Reset Primary to &Automatic"))
		self.resetPrimaryButton.Bind(wx.EVT_BUTTON, self.onResetPrimaryTable)
		prim_btn_sizer.Add(self.resetPrimaryButton, 0)

		sHelper.addItem(prim_btn_sizer)

		# =============================================================
		# 3. Active Secondary Braille Tables List
		# =============================================================
		sHelper.addItem(wx.StaticLine(self))
		# Translators: Section heading for the active secondary braille tables list
		sHelper.addItem(
			wx.StaticText(self, label=_("&Active Secondary Braille Tables (Auto-Detected):"))
		)

		self.tablesList = wx.ListBox(self, style=wx.LB_SINGLE)
		sHelper.addItem(self.tablesList)
		self.tablesList.Bind(wx.EVT_LISTBOX_DCLICK, self.onConfigureTable)
		self.tablesList.Bind(wx.EVT_CHAR_HOOK, self.onListKey)

		# Load active tables from config
		self.active_items: List[Dict[str, str]] = []
		raw_tables = cfg.get("activeTables")
		if raw_tables:
			if isinstance(raw_tables, str):
				table_files = [t.strip() for t in raw_tables.split(",") if t.strip()]
			else:
				table_files = list(raw_tables)
		else:
			raw_active = cfg.get("activeLanguages")
			if raw_active:
				if isinstance(raw_active, str):
					s_ids = [p.strip() for p in raw_active.split(",") if p.strip()]
				else:
					s_ids = list(raw_active)
				table_files = []
				for s_id in s_ids:
					tbl = cfg.get(f"table_{s_id}")
					if not tbl:
						info = scripts_data.get_script_info(s_id)
						tbl = info.default_output_table if info else "fa-ir-g1.utb"
					table_files.append(tbl)
			else:
				table_files = translator.get_active_secondary_tables()

		for tbl in table_files:
			s_info = scripts_data.resolve_table_to_script(tbl)
			inp_tbl = cfg.get(f"inputTable_{tbl}")
			if not inp_tbl or inp_tbl == "auto":
				inp_tbl = s_info.default_input_table if s_info else tbl
			self.active_items.append({
				"out_table": tbl,
				"inp_table": inp_tbl,
			})

		self.custom_dictionary_entries = scripts_data.parse_custom_dictionary(cfg.get("customDictionary", ""))
		self.refreshTablesList()

		# =============================================================
		# 3. Action Buttons (Add, Configure, Remove, Custom Dictionary)
		# =============================================================
		btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
		# Translators: Button to add a new secondary braille table
		self.addButton = wx.Button(self, label=_("&Add Table..."))
		self.addButton.Bind(wx.EVT_BUTTON, self.onAddTable)
		btn_sizer.Add(self.addButton, 0, wx.RIGHT, 5)

		# Translators: Button to configure the selected secondary braille table
		self.editButton = wx.Button(self, label=_("&Configure Table..."))
		self.editButton.Bind(wx.EVT_BUTTON, self.onConfigureTable)
		btn_sizer.Add(self.editButton, 0, wx.RIGHT, 5)

		# Translators: Button to remove the selected secondary braille table
		self.removeButton = wx.Button(self, label=_("&Remove Table"))
		self.removeButton.Bind(wx.EVT_BUTTON, self.onRemoveTable)
		btn_sizer.Add(self.removeButton, 0, wx.RIGHT, 5)

		# Translators: Button to auto-detect installed Windows keyboard languages and configure matching braille tables
		self.autoDetectButton = wx.Button(self, label=_("&Auto-Detect Keyboards..."))
		self.autoDetectButton.Bind(wx.EVT_BUTTON, self.onAutoDetectKeyboards)
		btn_sizer.Add(self.autoDetectButton, 0, wx.RIGHT, 5)

		# Translators: Button to open Custom Braille Dictionary dialog
		self.customDictButton = wx.Button(self, label=_("&Custom Dictionary..."))
		self.customDictButton.Bind(wx.EVT_BUTTON, self.onCustomDictionary)
		btn_sizer.Add(self.customDictButton, 0)

		sHelper.addItem(btn_sizer)

	def formatPrimaryItemDisplay(self, item: Dict[str, str]) -> str:
		if item["out_table"] == "auto":
			out_dn = _("Automatic (Use active NVDA output table)")
		else:
			out_dn = f"{self.tbl_names.get(item['out_table'], item['out_table'])} ({item['out_table']})"

		if item["inp_table"] == "auto":
			inp_dn = _("Automatic (Follow active NVDA input table)")
		else:
			inp_dn = self.tbl_names.get(item["inp_table"], item["inp_table"])
		return f"{out_dn}  —  Input: {inp_dn}"

	def refreshPrimaryTablesList(self, select_idx: int = -1) -> None:
		self.primaryTablesList.Clear()
		for item in self.primary_active_items:
			self.primaryTablesList.Append(self.formatPrimaryItemDisplay(item))
		if self.primary_active_items:
			if 0 <= select_idx < len(self.primary_active_items):
				self.primaryTablesList.SetSelection(select_idx)
			else:
				self.primaryTablesList.SetSelection(0)

	def onPrimaryListKey(self, event: wx.KeyEvent) -> None:
		key = event.GetKeyCode()
		if key == wx.WXK_DELETE:
			self.onRemovePrimaryTable(event)
		elif key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self.onConfigurePrimaryTable(event)
		else:
			event.Skip()

	def onAddPrimaryTable(self, event: wx.Event) -> None:
		existing_files = [item["out_table"] for item in self.primary_active_items if item["out_table"] != "auto"]
		if hasattr(self, "active_items"):
			existing_files.extend([item["out_table"] for item in self.active_items])
		dlg = AddTableDialog(
			self,
			existing_files,
			self.available_output_tables,
			self.available_input_tables,
			title=_("Add Primary Braille Table"),
		)
		if dlg.ShowModal() == wx.ID_OK:
			out_tbl, inp_tbl = dlg.get_result()
			if len(self.primary_active_items) == 1 and self.primary_active_items[0]["out_table"] == "auto":
				self.primary_active_items = [{"out_table": out_tbl, "inp_table": inp_tbl}]
			else:
				found = False
				for item in self.primary_active_items:
					if item["out_table"] == out_tbl:
						item["inp_table"] = inp_tbl
						found = True
						break
				if not found:
					self.primary_active_items.append({
						"out_table": out_tbl,
						"inp_table": inp_tbl,
					})
			self.refreshPrimaryTablesList(select_idx=len(self.primary_active_items) - 1)
		dlg.Destroy()

	def onConfigurePrimaryTable(self, event: wx.Event) -> None:
		sel = self.primaryTablesList.GetSelection()
		if sel == wx.NOT_FOUND or not (0 <= sel < len(self.primary_active_items)):
			# Translators: Message box text when no primary table is selected for configuration
			gui.messageBox(
				_("Please select a primary braille table from the list to configure."),
				_("Auto Braille"),
				wx.OK | wx.ICON_INFORMATION,
				self,
			)
			return

		item = self.primary_active_items[sel]
		dlg = EditTableDialog(
			self,
			item["out_table"],
			item["inp_table"],
			available_output_tables=self.available_output_tables,
			available_input_tables=self.available_input_tables,
			title=_("Configure Primary Braille Table"),
		)
		if dlg.ShowModal() == wx.ID_OK:
			out_tbl, inp_tbl = dlg.get_result()
			item["out_table"] = out_tbl
			item["inp_table"] = inp_tbl
			self.refreshPrimaryTablesList(select_idx=sel)
		dlg.Destroy()

	def onRemovePrimaryTable(self, event: wx.Event) -> None:
		sel = self.primaryTablesList.GetSelection()
		if sel == wx.NOT_FOUND or not (0 <= sel < len(self.primary_active_items)):
			return
		self.primary_active_items.pop(sel)
		if not self.primary_active_items:
			self.primary_active_items = [{"out_table": "auto", "inp_table": "auto"}]
		new_sel = min(sel, len(self.primary_active_items) - 1)
		self.refreshPrimaryTablesList(select_idx=new_sel)

	def onResetPrimaryTable(self, event: wx.Event) -> None:
		self.primary_active_items = [{"out_table": "auto", "inp_table": "auto"}]
		self.refreshPrimaryTablesList(select_idx=0)

	def formatItemDisplay(self, item: Dict[str, str]) -> str:
		out_dn = self.tbl_names.get(item["out_table"], item["out_table"])
		inp_dn = self.tbl_names.get(item["inp_table"], item["inp_table"])
		return f"{out_dn} ({item['out_table']})  —  Input: {inp_dn}"

	def refreshTablesList(self, select_idx: int = -1) -> None:
		self.tablesList.Clear()
		for item in self.active_items:
			self.tablesList.Append(self.formatItemDisplay(item))
		if self.active_items:
			if 0 <= select_idx < len(self.active_items):
				self.tablesList.SetSelection(select_idx)
			else:
				self.tablesList.SetSelection(0)

	def onListKey(self, event: wx.KeyEvent) -> None:
		key = event.GetKeyCode()
		if key == wx.WXK_DELETE:
			self.onRemoveTable(event)
		elif key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self.onConfigureTable(event)
		else:
			event.Skip()

	def selectedPrimaryOutTable(self) -> str:
		if hasattr(self, "primary_active_items") and self.primary_active_items:
			out_val = self.primary_active_items[0].get("out_table", "auto")
			if out_val != "auto" or not (hasattr(self, "primaryChoice") and self.primaryChoice):
				return out_val
		if hasattr(self, "primaryChoice") and self.primaryChoice:
			p_sel = self.primaryChoice.GetSelection()
			if p_sel > 0 and p_sel <= len(getattr(self, "sorted_output_tables", [])):
				return self.sorted_output_tables[p_sel - 1].fileName
		return "auto"

	def selectedPrimaryInpTable(self) -> str:
		if hasattr(self, "primary_active_items") and self.primary_active_items:
			inp_val = self.primary_active_items[0].get("inp_table", "auto")
			if inp_val != "auto" or not (hasattr(self, "primaryInputChoice") and self.primaryInputChoice):
				return inp_val
		if hasattr(self, "primaryInputChoice") and self.primaryInputChoice:
			pinp_sel = self.primaryInputChoice.GetSelection()
			if pinp_sel > 0 and pinp_sel <= len(getattr(self, "sorted_input_tables", [])):
				return self.sorted_input_tables[pinp_sel - 1].fileName
		return "auto"

	def onAddTable(self, event: wx.Event) -> None:
		existing_files = [item["out_table"] for item in self.active_items]
		if hasattr(self, "primary_active_items"):
			existing_files.extend([item["out_table"] for item in self.primary_active_items if item["out_table"] != "auto"])
		prim_file = self.selectedPrimaryOutTable()
		dlg = AddTableDialog(
			self,
			existing_files,
			self.available_output_tables,
			self.available_input_tables,
			primary_table_file=prim_file,
		)
		if dlg.ShowModal() == wx.ID_OK:
			out_tbl, inp_tbl = dlg.get_result()
			found = False
			for item in self.active_items:
				if item["out_table"] == out_tbl:
					item["inp_table"] = inp_tbl
					found = True
					break
			if not found:
				self.active_items.append({
					"out_table": out_tbl,
					"inp_table": inp_tbl,
				})
			self.refreshTablesList(select_idx=len(self.active_items) - 1)
		dlg.Destroy()

	def onConfigureTable(self, event: wx.Event) -> None:
		sel = self.tablesList.GetSelection()
		if sel == wx.NOT_FOUND or not (0 <= sel < len(self.active_items)):
			# Translators: Message box text when no table is selected for configuration
			# Translators: Title of message box dialogs
			gui.messageBox(
				_("Please select a braille table from the list to configure."),
				_("Auto Braille"),
				wx.OK | wx.ICON_INFORMATION,
				self,
			)
			return

		item = self.active_items[sel]
		dlg = EditTableDialog(
			self,
			item["out_table"],
			item["inp_table"],
			available_output_tables=self.available_output_tables,
			available_input_tables=self.available_input_tables,
		)
		if dlg.ShowModal() == wx.ID_OK:
			out_tbl, inp_tbl = dlg.get_result()
			item["out_table"] = out_tbl
			item["inp_table"] = inp_tbl
			self.refreshTablesList(select_idx=sel)
		dlg.Destroy()

	def onRemoveTable(self, event: wx.Event) -> None:
		sel = self.tablesList.GetSelection()
		if sel == wx.NOT_FOUND or not (0 <= sel < len(self.active_items)):
			return
		self.active_items.pop(sel)
		new_sel = min(sel, len(self.active_items) - 1)
		self.refreshTablesList(select_idx=new_sel)

	def onAutoDetectKeyboards(self, event: wx.Event) -> None:
		prim_file = self.selectedPrimaryOutTable()
		existing_files = [item["out_table"] for item in self.active_items]
		detection = input_sync.detect_keyboard_tables(
			available_output_tables=self.available_output_tables,
			available_input_tables=self.available_input_tables,
			primary_table=prim_file,
			existing_tables=existing_files,
		)

		new_candidates = detection.get("new_candidates", [])
		if not new_candidates:
			# Translators: Title of the auto-detect keyboards message box
			title = _("Auto-Detect Windows Keyboards")
			# Translators: Message shown when no new keyboard languages are detected in Windows
			msg = _("No new Windows keyboard languages detected. All installed keyboard layouts are already configured or match your primary language.")
			gui.messageBox(msg, title, wx.OK | wx.ICON_INFORMATION, self)
			return

		dlg = AutoDetectWizardDialog(
			self,
			detection,
			self.available_output_tables,
			self.available_input_tables,
		)
		if dlg.ShowModal() == wx.ID_OK:
			selected_tables = dlg.get_selected_tables()
			if selected_tables:
				added_count = 0
				for out_tbl, inp_tbl in selected_tables:
					found = False
					for item in self.active_items:
						if item["out_table"] == out_tbl:
							item["inp_table"] = inp_tbl
							found = True
							break
					if not found:
						self.active_items.append({
							"out_table": out_tbl,
							"inp_table": inp_tbl,
						})
						added_count += 1
				self.refreshTablesList(select_idx=len(self.active_items) - 1)
				# Translators: Spoken feedback when tables are added via the auto-detect wizard
				ui.message(_("Added %d braille tables from Windows keyboards.") % added_count)
		dlg.Destroy()

	def onCustomDictionary(self, event: wx.Event) -> None:
		dlg = CustomDictionaryDialog(
			self,
			self.custom_dictionary_entries,
			available_output_tables=self.available_output_tables,
		)
		if dlg.ShowModal() == wx.ID_OK:
			self.custom_dictionary_entries = dlg.get_entries()
		dlg.Destroy()

	def onSave(self) -> None:
		cfg = config.conf["autoBraille"]

		# Master switches & Primary tables
		cfg["enabled"] = self.enabledCheckbox.GetValue()
		cfg["autoSyncInputTable"] = self.autoSyncInputCb.GetValue()
		cfg["honorDocumentLang"] = self.honorDocLangCb.GetValue()
		cfg["grade2BoundaryGuard"] = self.grade2GuardCb.GetValue()
		cfg["detectLatinSubLanguages"] = self.detectLatinSubLanguagesCb.GetValue()
		cfg["detectMath"] = self.detectMathCb.GetValue()

		marker_sel = self.tactileMarkerChoice.GetSelection()
		if 0 <= marker_sel < len(self.tactileMarkerOptions):
			cfg["tactileMarker"] = self.tactileMarkerOptions[marker_sel][0]

		sc_sel = self.statusCellChoice.GetSelection()
		if 0 <= sc_sel < len(self.statusCellOptions):
			cfg["statusCellLanguage"] = self.statusCellOptions[sc_sel][0]

		# Save Active Primary Tables
		if hasattr(self, "primary_active_items") and self.primary_active_items:
			prim_out_list = [item["out_table"] for item in self.primary_active_items]
			cfg["activePrimaryTables"] = ",".join(prim_out_list)

			for item in self.primary_active_items:
				tbl = item["out_table"]
				inp_tbl = item["inp_table"]
				if tbl != "auto":
					cfg[f"inputTable_{tbl}"] = inp_tbl

		prim_out = self.selectedPrimaryOutTable()
		prim_inp = self.selectedPrimaryInpTable()
		cfg["primaryTable"] = prim_out
		cfg["primaryInputTable"] = prim_inp

		math_sel = self.mathTableChoice.GetSelection()
		if 0 <= math_sel < len(self.math_tables):
			cfg["mathTable"] = self.math_tables[math_sel].fileName

		if prim_out == "auto":
			cfg["primaryLanguage"] = "auto"
		else:
			prim_script = scripts_data.resolve_table_to_script(prim_out)
			cfg["primaryLanguage"] = prim_script.id if prim_script else "latin"

		cfg["customDictionary"] = scripts_data.serialize_custom_dictionary(self.custom_dictionary_entries)

		# Save Active Tables list
		active_out_list = [item["out_table"] for item in self.active_items]
		cfg["activeTables"] = ",".join(active_out_list)

		# Save per-table input table and sync script keys
		active_script_ids = []
		for item in self.active_items:
			tbl = item["out_table"]
			inp_tbl = item["inp_table"]
			cfg[f"inputTable_{tbl}"] = inp_tbl

			s_info = scripts_data.resolve_table_to_script(tbl)
			if s_info:
				active_script_ids.append(s_info.id)
				cfg[f"enable_{s_info.id}"] = True
				cfg[f"table_{s_info.id}"] = tbl
				cfg[f"enable_input_{s_info.id}"] = True
				cfg[f"input_table_{s_info.id}"] = inp_tbl

				legacy_enable = translator.LEGACY_ENABLE_KEYS.get(s_info.id)
				if legacy_enable:
					cfg[legacy_enable] = True
				legacy_table = translator.LEGACY_TABLE_KEYS.get(s_info.id)
				if legacy_table:
					cfg[legacy_table] = tbl

		cfg["activeLanguages"] = ",".join(active_script_ids)

		# Invalidate internal translation, regex, and input caches
		input_sync.invalidate_cache()
		translator._table_path_cache.clear()
		translator._table_chain_cache.clear()
		segmenter.clear_regex_cache()

		# Refresh braille display output immediately
		if getattr(braille, "handler", None) and api.getFocusObject():
			braille.handler.handleGainFocus(api.getFocusObject())

		# Apply status cells immediately
		global _running_plugin
		plugin = _running_plugin
		if not plugin and hasattr(globalPluginHandler, "runningPlugins"):
			rps = globalPluginHandler.runningPlugins
			if isinstance(rps, dict):
				plugin = rps.get(GlobalPlugin)
			elif isinstance(rps, (list, tuple, set)):
				for p in rps:
					if isinstance(p, GlobalPlugin):
						plugin = p
						break
		if plugin and hasattr(plugin, "apply_status_cells"):
			plugin.apply_status_cells(update_display=True)


_orig_braille_input: Optional[Callable[..., Any]] = None
_running_plugin: Optional[GlobalPlugin] = None


def _hooked_braille_input(handler_self: Any, dots: int, *args: Any, **kwargs: Any) -> Any:
	"""Intercept Perkins dot entry and ensure input table matches active keyboard layout."""
	try:
		if config.conf.get("autoBraille", {}).get("autoSyncInputTable", True):
			input_sync.sync_input_table()
	except Exception:
		pass
	if _orig_braille_input:
		return _orig_braille_input(handler_self, dots, *args, **kwargs)


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	"""Global plugin hooking translation and Perkins input for universal multi-script braille."""

	scriptCategory = _("Auto Braille")

	def __init__(self) -> None:
		super().__init__()
		global _orig_braille_input, _running_plugin
		_running_plugin = self

		# Hook output translation safely
		if louisHelper.translate != self._hooked_translate:
			self._orig_translate = louisHelper.translate
			louisHelper.translate = self._hooked_translate
		else:
			self._orig_translate = getattr(self, "_orig_translate", louisHelper.translate)

		# Hook Perkins braille keyboard input safely without re-wrapping
		bih = getattr(brailleInput, "BrailleInputHandler", None)
		current_input = getattr(bih, "input", None) if bih else None
		if bih and current_input and current_input != _hooked_braille_input:
			_orig_braille_input = current_input
			bih.input = _hooked_braille_input

		# Register configuration profile switch handler
		if hasattr(config, "post_configProfileSwitch"):
			try:
				config.post_configProfileSwitch.register(self.onConfigProfileSwitch)
			except Exception:
				log.warning("Auto Braille: could not register post_configProfileSwitch", exc_info=True)

		if not getattr(getattr(globalVars, "appArgs", None), "secureMode", False):
			try:
				from gui.settingsDialogs import NVDASettingsDialog

				if AutoBrailleSettingsPanel not in NVDASettingsDialog.categoryClasses:
					NVDASettingsDialog.categoryClasses.append(AutoBrailleSettingsPanel)
			except Exception:
				log.warning("Auto Braille: could not register settings panel", exc_info=True)

		log.info("Auto Braille loaded successfully with streamlined active languages manager")

	def terminate(self) -> None:
		global _orig_braille_input, _running_plugin
		if _running_plugin is self:
			_running_plugin = None

		if hasattr(config, "post_configProfileSwitch"):
			try:
				config.post_configProfileSwitch.unregister(self.onConfigProfileSwitch)
			except Exception:
				pass

		if hasattr(self, "_orig_translate") and louisHelper.translate == self._hooked_translate:
			louisHelper.translate = self._orig_translate
		bih = getattr(brailleInput, "BrailleInputHandler", None)
		if _orig_braille_input and bih and getattr(bih, "input", None) == _hooked_braille_input:
			bih.input = _orig_braille_input
			_orig_braille_input = None
		if not getattr(getattr(globalVars, "appArgs", None), "secureMode", False):
			try:
				from gui.settingsDialogs import NVDASettingsDialog

				if AutoBrailleSettingsPanel in NVDASettingsDialog.categoryClasses:
					NVDASettingsDialog.categoryClasses.remove(AutoBrailleSettingsPanel)
			except Exception:
				pass
		super().terminate()

	def onConfigProfileSwitch(self) -> None:
		"""Invalidate translation and input caches when NVDA configuration profile switches."""
		try:
			input_sync.invalidate_cache()
			translator._table_path_cache.clear()
			translator._table_chain_cache.clear()
			segmenter.clear_regex_cache()
			if brailleInput.handler and config.conf.get("autoBraille", {}).get("autoSyncInputTable", True):
				input_sync.sync_input_table()
			if braille.handler and api.getFocusObject():
				braille.handler.handleGainFocus(api.getFocusObject())
			self.apply_status_cells(update_display=True)
		except Exception:
			log.warning("Auto Braille: error handling profile switch", exc_info=True)

	def apply_status_cells(self, update_display: bool = False) -> None:
		"""Render tactile 2-letter language code to hardware status cells if available."""
		try:
			if not braille.handler or not getattr(braille.handler, "display", None):
				return
			num_status = getattr(braille.handler.display, "numStatusCells", 0)
			if num_status < 2:
				return
			cfg = config.conf.get("autoBraille", {})
			mode = cfg.get("statusCellLanguage", "none")
			if mode == "none":
				return
			if mode == "primary":
				target_lang = translator.get_primary_script()
			else:
				target_lang = getattr(translator, "last_active_language", "en")
			dots = scripts_data.get_status_cell_dots_for_lang(target_lang)
			if hasattr(braille.handler, "statusCells") and isinstance(braille.handler.statusCells, list):
				if len(braille.handler.statusCells) >= 2:
					braille.handler.statusCells[0] = dots[0]
					braille.handler.statusCells[1] = dots[1]
					if update_display and hasattr(braille.handler.display, "display"):
						braille.handler.display.display(
							getattr(braille.handler, "cells", []),
							statusCells=braille.handler.statusCells,
						)
		except Exception:
			pass

	def event_gainFocus(self, obj: Any, nextHandler: Callable[..., Any]) -> None:
		"""Synchronize braille input table when active application or window changes."""
		nextHandler()
		try:
			# Zero overhead during NVDA startup: only sync if brailleInput handler is active
			if brailleInput.handler and config.conf.get("autoBraille", {}).get("autoSyncInputTable", True):
				input_sync.sync_input_table()
		except Exception:
			pass

	def _hooked_translate(
		self,
		tableList: List[str],
		inbuf: str,
		typeform: Optional[List[int]] = None,
		mode: int = 0,
		cursorPos: Optional[int] = None,
	) -> Tuple[List[int], List[int], List[int], Optional[int]]:
		"""Wrapper around louisHelper.translate intercepting multi-script text."""
		if not config.conf.get("autoBraille", {}).get("enabled", True) or not inbuf:
			return self._orig_translate(tableList, inbuf, typeform=typeform, mode=mode, cursorPos=cursorPos)

		original_inbuf = inbuf
		offset_converters: List[Any] = []
		if any(_emoji_sequence_end(inbuf, index) is not None for index in range(len(inbuf))):
			import languageHandler

			emoji_converter = _EmojiDescriptionOffsetConverter(inbuf, languageHandler.getLanguage())
			if emoji_converter.encoded != inbuf:
				offset_converters.append(emoji_converter)
				inbuf = emoji_converter.encoded
		if config.conf.get("braille", {}).get("unicodeNormalization", False):
			from textUtils import (
				UnicodeNormalizationOffsetConverter,
				isUnicodeNormalized,
			)

			if not isUnicodeNormalized(inbuf):
				offset_converters.append(UnicodeNormalizationOffsetConverter(inbuf))
				inbuf = offset_converters[-1].encoded

		def offset_to_original(index: int) -> int:
			for converter in reversed(offset_converters):
				index = converter.encodedToStrOffsets(index)
			return index

		def offset_to_encoded(index: int) -> int:
			for converter in offset_converters:
				index = converter.strToEncodedOffsets(index)
			return index

		if offset_converters:
			if typeform is not None:
				typeform = [
					typeform[offset_to_original(index)]
					for index in range(offset_converters[-1].encodedStringLength)
				]
			if cursorPos is not None:
				if cursorPos == len(original_inbuf):
					cursorPos = offset_converters[-1].encodedStringLength
				else:
					for converter in offset_converters:
						cursorPos = converter.strToEncodedOffsets(cursorPos)

		def restore_transformation_offsets(
			result: Tuple[List[int], List[int], List[int], Optional[int]],
		) -> Tuple[List[int], List[int], List[int], Optional[int]]:
			if not offset_converters:
				return result
			cells, b2r, r2b, cur = result
			b2r = [offset_to_original(index) for index in b2r]
			r2b = [
				r2b[offset_to_encoded(index)]
				for index in range(len(original_inbuf))
			]
			return cells, b2r, r2b, cur

		primary_script = translator.get_primary_script(tableList)
		enabled_scripts = translator.get_enabled_scripts(tableList)
		secondary_scripts = {s for s in enabled_scripts if s != primary_script}

		doc_spans: Optional[List[Tuple[int, int, str]]] = None
		if config.conf.get("autoBraille", {}).get("honorDocumentLang", True):
			try:
				obj = api.getFocusObject()
				if obj:
					doc_lang = getattr(obj, "language", None)
					if not doc_lang and hasattr(obj, "makeTextInfo"):
						try:
							from textInfos import POSITION_CARET
							ti = obj.makeTextInfo(POSITION_CARET)
							if ti:
								fields = ti.getTextWithFields(formatConfig={"fontAttributeReporting": 0})
								for cmd in fields:
									if hasattr(cmd, "command") and cmd.command == "formatChange" and hasattr(cmd, "field"):
										doc_lang = cmd.field.get("language")
										if doc_lang:
											break
						except Exception:
							pass
					if doc_lang:
						doc_spans = [(0, len(inbuf), doc_lang)]
			except Exception:
				pass

		tactile_marker = config.conf.get("autoBraille", {}).get("tactileMarker", "none")
		cfg_ab = config.conf.get("autoBraille", {})
		has_math = cfg_ab.get("detectMath", True) and scripts_data.has_math_candidate(inbuf)
		active_latin = translator.get_active_latin_tables(tableList)
		has_latin_sub = (
			cfg_ab.get("detectLatinSubLanguages", True)
			and len(active_latin) > 1
			and scripts_data.has_non_ascii_latin(inbuf)
		)
		has_custom_dict = bool(cfg_ab.get("customDictionary", "").strip() not in ("", "[]"))

		has_multiple_primary = len(translator.get_candidate_tables_for_script(primary_script, tableList)) > 1

		has_doc_divergence = False
		if doc_spans:
			for _, _, dlang in doc_spans:
				if dlang:
					d_script = scripts_data.resolve_doc_lang_to_script(dlang)
					if d_script and d_script.id != primary_script:
						has_doc_divergence = True
						break
			if len(doc_spans) > 1:
				has_doc_divergence = True

		# Fast check: If text contains no characters belonging to any enabled secondary script, no divergent doc spans, no multiple primary tables, no tactile markers, no math candidate, no latin sub-language diacritics, and no custom dictionary
		if (
			not has_multiple_primary
			and not has_doc_divergence
			and tactile_marker == "none"
			and not has_math
			and not has_latin_sub
			and not has_custom_dict
			and not segmenter.has_secondary_scripts(inbuf, secondary_scripts)
		):
			self.apply_status_cells(update_display=False)
			primary_tbl = cfg_ab.get("primaryTable", "auto")
			if primary_tbl and primary_tbl != "auto":
				chain = translator.get_table_chain_for_file(primary_tbl)
				result = self._orig_translate(
					chain,
					inbuf,
					typeform=typeform,
					mode=mode,
					cursorPos=cursorPos,
				)
			else:
				result = self._orig_translate(
					tableList,
					inbuf,
					typeform=typeform,
					mode=mode,
					cursorPos=cursorPos,
				)
			return restore_transformation_offsets(result)

		# Mixed or secondary script detected, doc spans present, or tactile markers active
		result = translator.multi_script_translate(
			self._orig_translate,
			tableList,
			inbuf,
			typeform=typeform,
			mode=mode,
			cursorPos=cursorPos,
			doc_lang_spans=doc_spans,
		)
		self.apply_status_cells(update_display=False)
		return restore_transformation_offsets(result)

	# Translators: Description for gesture script that toggles multi-script translation on and off
	# Translators: Category name for Auto Braille gesture commands in NVDA Input Gestures
	@script(
		description=_("Toggles automatic universal multi-script braille translation on and off"),
		category=_("Auto Braille"),
	)
	def script_toggleAutoBraille(self, gesture: Any) -> None:
		new_val = not config.conf.get("autoBraille", {}).get("enabled", True)
		config.conf["autoBraille"]["enabled"] = new_val
		if new_val:
			# Translators: Announcement when Auto Braille translation is enabled
			msg = _("Auto Braille enabled")
		else:
			# Translators: Announcement when Auto Braille translation is disabled
			msg = _("Auto Braille disabled")
		ui.message(msg)
		if braille.handler and api.getFocusObject():
			braille.handler.handleGainFocus(api.getFocusObject())

	# Translators: Description for gesture script that cycles Perkins braille keyboard input language
	# Translators: Category name for Auto Braille gesture commands in NVDA Input Gestures
	@script(
		description=_("Cycles or toggles Perkins braille keyboard input language"),
		category=_("Auto Braille"),
	)
	def script_toggleBrailleInputLanguage(self, gesture: Any) -> None:
		input_sync.toggle_input_language()

	# Translators: Description for gesture script that cycles through secondary braille tables
	# Translators: Category name for Auto Braille gesture commands in NVDA Input Gestures
	@script(
		description=_("Cycles through active secondary braille tables"),
		category=_("Auto Braille"),
	)
	def script_cycleSecondaryTable(self, gesture: Any) -> None:
		cfg = config.conf.get("autoBraille", {})
		raw_tables = cfg.get("activeTables", "")
		if isinstance(raw_tables, str):
			tables = [t.strip() for t in raw_tables.split(",") if t.strip()]
		else:
			tables = list(raw_tables)
		if len(tables) <= 1:
			# Translators: Spoken feedback when only one secondary table is configured
			ui.message(_("Only one secondary table configured."))
			return

		# Rotate tables list so next table is at front
		tables = tables[1:] + tables[:1]
		config.conf["autoBraille"]["activeTables"] = ",".join(tables)
		new_active = tables[0]

		input_sync.invalidate_cache()
		translator._table_chain_cache.clear()
		segmenter.clear_regex_cache()

		table_disp = new_active
		try:
			for t in brailleTables.listTables():
				if t.fileName == new_active:
					table_disp = t.displayName
					break
		except Exception:
			pass

		lang_name = scripts_data.get_language_name_for_table(new_active, table_disp)
		# Translators: Spoken and braille message when secondary braille table is cycled
		msg = _("Secondary braille table: %s (%s)") % (lang_name, table_disp)
		ui.message(msg)
		if braille.handler:
			try:
				braille.handler.message(msg)
				if api.getFocusObject():
					braille.handler.handleGainFocus(api.getFocusObject())
			except Exception:
				pass

	# Translators: Description for gesture script that cycles primary braille tables
	# Translators: Category name for Auto Braille gesture commands in NVDA Input Gestures
	@script(
		description=_("Cycles primary braille table between configured languages"),
		category=_("Auto Braille"),
	)
	def script_cyclePrimaryTable(self, gesture: Any) -> None:
		cfg = config.conf.get("autoBraille", {})
		cur_primary = cfg.get("primaryTable", "auto")
		raw_tables = cfg.get("activeTables", "")
		if isinstance(raw_tables, str):
			sec_tables = [t.strip() for t in raw_tables.split(",") if t.strip()]
		else:
			sec_tables = list(raw_tables)
		if not sec_tables:
			# Translators: Spoken feedback when no tables are available to cycle
			ui.message(_("No secondary tables available to cycle."))
			return

		# Swap current primary with first secondary table
		first_sec = sec_tables[0]
		if cur_primary != "auto":
			sec_tables[0] = cur_primary
		else:
			sec_tables = sec_tables[1:]
		config.conf["autoBraille"]["primaryTable"] = first_sec
		config.conf["autoBraille"]["activeTables"] = ",".join(sec_tables)

		prim_script = scripts_data.resolve_table_to_script(first_sec)
		if prim_script:
			config.conf["autoBraille"]["primaryLanguage"] = prim_script.id

		input_sync.invalidate_cache()
		translator._table_chain_cache.clear()
		segmenter.clear_regex_cache()

		table_disp = first_sec
		try:
			for t in brailleTables.listTables():
				if t.fileName == first_sec:
					table_disp = t.displayName
					break
		except Exception:
			pass

		lang_name = scripts_data.get_language_name_for_table(first_sec, table_disp)
		# Translators: Spoken and braille message when primary braille table is cycled
		msg = _("Primary braille table: %s (%s)") % (lang_name, table_disp)
		ui.message(msg)
		if braille.handler:
			try:
				braille.handler.message(msg)
				if api.getFocusObject():
					braille.handler.handleGainFocus(api.getFocusObject())
			except Exception:
				pass

	# Translators: Description for gesture script that toggles Math formula auto-detection
	# Translators: Category name for Auto Braille gesture commands in NVDA Input Gestures
	@script(
		description=_("Toggles automatic Math and STEM formula detection on and off"),
		category=_("Auto Braille"),
	)
	def script_toggleMathDetection(self, gesture: Any) -> None:
		cfg = config.conf.get("autoBraille", {})
		new_val = not cfg.get("detectMath", True)
		config.conf["autoBraille"]["detectMath"] = new_val
		if new_val:
			# Translators: Announcement when Math formula detection is enabled
			msg = _("Math auto-detection enabled")
		else:
			# Translators: Announcement when Math formula detection is disabled
			msg = _("Math auto-detection disabled")
		ui.message(msg)
		if braille.handler:
			try:
				braille.handler.message(msg)
				if api.getFocusObject():
					braille.handler.handleGainFocus(api.getFocusObject())
			except Exception:
				pass

	# Translators: Description for gesture script that announces character, language, and table at caret
	# Translators: Category name for Auto Braille gesture commands in NVDA Input Gestures
	@script(
		description=_("Announces the language and braille table at the caret or review cursor"),
		category=_("Auto Braille"),
	)
	def script_announceLanguageAtCaret(self, gesture: Any) -> None:
		obj = api.getFocusObject()
		char = ""
		doc_lang = None

		# 1. Try to get character and formatting at caret
		if obj:
			try:
				from textInfos import POSITION_CARET, UNIT_CHARACTER
				info = obj.makeTextInfo(POSITION_CARET)
				char_info = info.copy()
				char_info.expand(UNIT_CHARACTER)
				char = char_info.text
				# Check for document language format field
				try:
					fields = char_info.getTextWithFields(formatConfig={"fontAttributeReporting": 0})
					for cmd in fields:
						if hasattr(cmd, "command") and cmd.command == "formatChange" and hasattr(cmd, "field"):
							doc_lang = cmd.field.get("language")
							if doc_lang:
								break
				except Exception:
					pass
			except Exception:
				pass

		# 2. Try review position if caret didn't yield text
		if not char:
			try:
				from textInfos import UNIT_CHARACTER
				rev_info = api.getReviewPosition()
				if rev_info:
					c_info = rev_info.copy()
					c_info.expand(UNIT_CHARACTER)
					char = c_info.text
			except Exception:
				pass

		# 3. Resolve script and table
		s_info = None
		specific_table = None
		if doc_lang and config.conf.get("autoBraille", {}).get("honorDocumentLang", True):
			resolved = scripts_data.resolve_doc_lang_to_script(doc_lang)
			if resolved and (not char or scripts_data.is_script_compatible(char, resolved.id)):
				s_info = resolved
				specific_table = scripts_data.resolve_doc_lang_to_table(doc_lang)

		if not s_info:
			if char:
				s_info = scripts_data.get_script_for_char(char)
			else:
				s_info = scripts_data.get_script_info(translator.get_primary_script())

		if not s_info:
			s_info = scripts_data.get_script_info("latin")

		table_chain = translator.get_script_table_chain(
			s_info.id if s_info else "latin",
			[],
			text_sample=char,
			doc_table=specific_table,
		)
		table_file = os.path.basename(table_chain[0]) if table_chain else "en-ueb-g1.ctb"

		table_disp = table_file
		try:
			for t in brailleTables.listTables():
				if t.fileName == table_file:
					table_disp = t.displayName
					break
		except Exception:
			pass

		# Get concise, specific language name (e.g. 'Persian', 'Arabic', 'English (Unified)', 'French')
		lang_name = scripts_data.get_language_name_for_table(table_file, table_disp)

		# Translators: Spoken and braille announcement for character and writing system at caret (first %s is character, second %s is language name, third %s is braille table)
		if char and not char.isspace():
			msg = _("%s: %s (%s)") % (char, lang_name, table_disp)
		else:
			# Translators: Spoken and braille announcement for language at caret when on whitespace (first %s is language name, second %s is braille table)
			msg = _("%s (%s)") % (lang_name, table_disp)

		ui.message(msg)
		if braille.handler:
			try:
				braille.handler.message(msg)
			except Exception:
				pass

