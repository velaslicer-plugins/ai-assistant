"""The actions the model may ask for: one client tool per command of the assistant core, given to Codex as
dynamicTools. When Codex calls one (item/tool/call), the shell checks the arguments itself, asks the user on a card
(read-only actions excepted), runs the command through the core's service mode (`slicer-ai --stdio`) and hands the result
back as the tool's answer. The model has no terminal, no file writing and no network: these tools are all it can do.
"""

import base64
import json
import os
import subprocess
import threading
import itertools

# name -> (core command, needs the user's confirmation, JSON schema of the arguments, description for the model, flow).
# flow "preview": the card asks the user "preview first or finish directly" (buttons, not the model) and the
# core gets mode = preview / direct; a preview comes back as a preview card (Apply / Modify / Cancel) and only Apply writes.
TOOLS = {
    "model_context": ("context", False, {"type": "object", "additionalProperties": False, "properties": {}},
                      "Read the open model: objects with their sizes, every filament of the project (colour, material; a "
                      "mixed filament with what it mixes and its shown colour), the filaments loaded on the printer and how "
                      "they differ from the project's, layer height, nozzle. Changes nothing.", None),
    # The first question when colouring (D-PLG-006 27): the shell reads the printer's filaments through the core and,
    # when they are known, asks the user with two buttons whether to follow the photo's colours or combine the printer's.
    "choose_colour_way": ("printer-filaments", False, {"type": "object", "additionalProperties": False, "properties": {}},
                          "Ask the user once, with buttons, how to colour the model: like the photo's colours (the "
                          "project's filament colours are changed to them) or combined from the filaments loaded on the "
                          "printer. Answers choice photo or printer; when the printer's filaments are unknown it answers "
                          "photo with the reason and asks nothing.", "choice"),
    "paint_from_image": ("paint-from-image", True, {
        "type": "object", "additionalProperties": False, "required": ["image"],
        "properties": {
            "image": {"type": "string", "description": "Path of a picture the user attached (given in the message)."},
            "object": {"type": "integer", "minimum": 0, "description": "Object index; leave out when there is one object."},
            "part": {"type": "integer", "minimum": 0, "description": "Part index; leave out when the object has one part."},
            "colours": {"type": "string", "description": "auto, or the filament slots to use, e.g. 1,2,4."},
            "hints": {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 5,
                      "description": "The user's colour wishes in plain words, e.g. use black instead of blue."},
            "detail": {"type": "string", "enum": ["low", "normal", "high"]},
            "use_mixed": {"type": "boolean", "description": "Also use mixed filaments. Only when the user explicitly asked for "
                                                            "mixed filaments; by default only the physical ones are used."},
            "accept_colours": {"type": "boolean", "description": "Paint with the loaded filaments although the picture's main "
                                                                 "colours are missing. Only after the user agreed to that."},
            "from_view": {"type": "boolean", "description": "The user turned the model in the 3D view to about the photo's angle "
                                                            "and wants it lined up from that view."},
        }},
        "Colour the model like a reference picture. The plugin asks the user whether to see a preview first or finish "
        "directly; a preview is written only when the user presses Apply on its card.", "preview"),
    "undo_step": ("undo", True, {
        "type": "object", "additionalProperties": False,
        "properties": {"step": {"type": "string", "pattern": "^[sa][0-9]{1,6}$", "description": "The step to undo, e.g. s3 or a2; default the last."},
                       "force": {"type": "boolean", "description": "Undo even when the colours (or the project) were changed again after that step."}}},
        "Undo a step made by these actions.", None),
    # Adjusting the model: the same "preview first or finish directly" card as paint.
    "resize": ("resize", True, {
        "type": "object", "additionalProperties": False,
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; leave out to use the selected object."},
            "factor": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "description": "Scale factor, e.g. 1.5 for 150 %."},
            "axis": {"type": "string", "enum": ["x", "y", "z", "longest"],
                     "description": "With factor: scale only along this direction. With target_mm: the direction the size is for (default longest)."},
            "target_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000, "description": "New size in mm along axis."},
            "keep_proportions": {"type": "boolean", "description": "With target_mm: scale the other directions too (default true)."},
        }},
        "Make the model bigger or smaller: in proportion, along one direction, or to a size in mm (e.g. 200 mm long). "
        "Warns when it would not fit the printer.", "preview"),
    "stretch_section": ("stretch-section", True, {
        "type": "object", "additionalProperties": False,
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; leave out to use the selected object."},
            "change_mm": {"type": "number", "minimum": -10000, "maximum": 10000, "description": "Longer (positive) or shorter (negative), mm."},
            "new_length_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000, "description": "New length of the section, mm."},
            "total_length_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000,
                                "description": "New overall length of the whole model along its long axis, mm, when the user gives the total "
                                               "(e.g. the sword 12 cm long); only the section changes."},
            "segment": {"type": "integer", "minimum": 1, "description": "A stretchable segment number from an earlier result."},
            "zone": {"type": "integer", "minimum": 1, "description": "A zone number from an earlier result, when the user names a part (e.g. the grip)."},
            "from_mm": {"type": "number", "minimum": 0, "maximum": 10000, "description": "Section start, mm from the low end."},
            "to_mm": {"type": "number", "minimum": 0, "maximum": 10000, "description": "Section end, mm from the low end."},
        }},
        "Lengthen or shorten one section of the model along its long axis (e.g. the blade 3 cm longer); the rest keeps its size "
        "and colours. Without a section it picks one that stretches without visible distortion. Results list the stretchable "
        "segments and the model's zones (mm from the low end, widths) so the user can choose another.", "preview"),
    "resize_keep_walls": ("resize-keep-walls", True, {
        "type": "object", "additionalProperties": False,
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; leave out to use the selected object."},
            "target_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000, "description": "New width (diameter for a round model), mm."},
            "at": {"type": "string", "enum": ["bottom", "top", "overall"],
                   "description": "Where the width is measured: the bottom, the top (rim), or overall (default)."},
            "factor": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "description": "Instead of target_mm: scale factor across X and Y."},
            "allow_plain": {"type": "boolean", "description": "Only after the user agreed: scale a solid model across X and Y plainly."},
            "height_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000, "description": "New overall height in mm (round models)."},
            "exact_height": {"type": "boolean", "description": "With a pattern: reach height_mm exactly (plain wall for the rest) instead of the "
                                                               "nearest whole number of pattern rows."},
            "pattern_fill": {"type": "string", "enum": ["repeat", "plain"],
                             "description": "Taller with a pattern: repeat its rows (default) or only lengthen the plain wall beside it "
                                            "(when the user agreed after the pattern had no clear repeat)."},
        }},
        "Make a hollow, thin-walled model (a cup, a vase, a box) narrower or wider across (X, Y) while its height and the thickness of its "
        "walls, bottom and handle stay as they are (e.g. the cup's bottom 5 cm across). A solid model is scaled across X and Y plainly and "
        "the result says so.", "preview"),
    # Symmetrize and cut to keep a region (C-AI-001 30): both replace the part's mesh (and its paint) with one
    # object.mesh_replace; check_only / cut_keep without planes or a line change nothing (no question card, see writes()).
    "symmetrize": ("symmetrize", True, {
        "type": "object", "additionalProperties": False,
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; leave out to use the selected object."},
            "keep": {"type": "string", "enum": ["auto", "+x", "-x", "+y", "-y", "+z", "-z", "left", "right"],
                     "description": "Which half to keep: auto (the cleaner half), a world side of the plane, or left / right "
                                    "as seen in the app's view 'view'."},
            "view": {"type": "string", "enum": ["front", "back", "left", "right"],
                     "description": "With keep left / right: the app's view the user means (default front)."},
            "region_z_mm": {"type": "array", "items": {"type": "number", "minimum": -10000, "maximum": 10000},
                            "minItems": 2, "maxItems": 2,
                            "description": "Only this height range (world mm) counts for finding the plane, e.g. above a base "
                                           "that is not symmetric."},
            "check_only": {"type": "boolean", "description": "Only report the mirror plane and the match; change nothing."},
        }},
        "Make a model mirror-symmetric: find its mirror plane and say how well the two sides match; if they match well "
        "enough, keep one half and mirror it onto the other as one closed piece, the paint mirrored too. A model that is not "
        "symmetric is refused and nothing changes. check_only only reports the plane and the match.", "preview"),
    "cut_keep": ("cut-keep", True, {
        "type": "object", "additionalProperties": False,
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; leave out to use the selected object."},
            "planes": {"type": "array", "minItems": 1, "maxItems": 8,
                       "items": {"type": "object", "additionalProperties": False, "required": ["point", "normal"],
                                 "properties": {
                                     "point": {"type": "array", "minItems": 3, "maxItems": 3,
                                               "items": {"type": "number", "minimum": -10000, "maximum": 10000},
                                               "description": "A point on the plane, world mm."},
                                     "normal": {"type": "array", "minItems": 3, "maxItems": 3,
                                                "items": {"type": "number", "minimum": -10000, "maximum": 10000},
                                                "description": "Points toward the part to keep."}}},
                       "description": "Cut planes; what is kept is on the normal's side of every plane."},
            "line": {"type": "object", "additionalProperties": False, "required": ["view", "points", "keep_point"],
                     "properties": {
                         "view": {"type": "string", "enum": ["front", "back", "left", "right", "top", "bottom"]},
                         "points": {"type": "array", "minItems": 2, "maxItems": 12,
                                    "items": {"type": "array", "minItems": 2, "maxItems": 2,
                                              "items": {"type": "number", "minimum": -100000, "maximum": 100000}},
                                    "description": "The line's corners in pixels of that view's picture."},
                         "keep_point": {"type": "array", "minItems": 2, "maxItems": 2,
                                        "items": {"type": "number", "minimum": -100000, "maximum": 100000},
                                        "description": "A pixel on the part to keep."}},
                     "description": "A cut line on the picture of one view, as returned by this action without planes or line."},
            "views": {"type": "array", "minItems": 1, "maxItems": 5,
                      "items": {"type": "string", "enum": ["front", "back", "left", "right", "top"]},
                      "description": "Without planes or line: which views to draw (default front and right)."},
        }},
        "Keep only a region of the model (e.g. only the head and neck): cut along one or several flat planes, close the cut "
        "faces, remove the loose bits the cut leaves, put a level bottom cut on the bed and say whether the result stands. "
        "The planes are given in world mm, or as a line drawn on a picture of the app's view: called with neither, it "
        "returns the pictures (front and right by default, with a pixel grid) for you to read the line's points from. A "
        "U-shaped line gives a flat bottom and two side cuts; what is kept must lie on the keep side of every cut.", "preview"),
    "place": ("place", True, {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; leave out to use the selected object."},
            "action": {"type": "string", "enum": ["auto_orient", "lay_flat", "center", "arrange", "rotate"]},
            "center": {"type": "boolean", "description": "Also move it to the middle of the plate."},
            "face": {"type": "integer", "minimum": 1, "description": "lay_flat: face number from an earlier result (default the largest flat face)."},
            "degrees": {"type": "array", "items": {"type": "number", "minimum": -360, "maximum": 360}, "minItems": 3, "maxItems": 3,
                        "description": "rotate: degrees about X, Y, Z."},
        }},
        "Place the model on the plate: a good orientation chosen automatically, lay it flat on a face, centre it, arrange "
        "several objects, or rotate it by given degrees.", "preview"),
    "tune_params": ("tune-params", True, {
        "type": "object", "additionalProperties": False, "required": ["intents"],
        "properties": {
            "intents": {"type": "array", "minItems": 1, "maxItems": 4,
                        "items": {"type": "string", "enum": ["stronger", "smoother", "save_material", "faster", "finer_detail", "watertight"]},
                        "description": "What the user wants, most important first."},
            "level": {"type": "string", "enum": ["light", "normal", "strong"], "description": "How far to go (default normal)."},
            "object": {"type": "integer", "minimum": 0, "description": "Only this object; leave out to change the whole project."},
        }},
        "Change print settings for what the user wants (stronger, smoother surface, less filament, faster, finer detail, "
        "watertight). Shows every setting with its old and new value and why.", "preview"),
    # Paint by description: number the model's pieces on pictures (read-only; the pictures go to the model), then paint
    # the numbers the user means (the same "preview first or finish directly" card).
    "find_regions": ("find-regions", False, {
        "type": "object", "additionalProperties": False,
        "properties": {"object": {"type": "integer", "minimum": 0, "description": "Object index; leave out to use the selected object."},
                       "image": {"type": "string", "description": "Path of a reference photo the user attached, when the model is to be "
                                                                 "coloured like it: the pieces are also drawn at the photo's angle beside "
                                                                 "it and the photo's colours are matched to the loaded filaments."}}},
        "Number the pieces of the model a user could name (parts, separate shells, bumps and pits such as eyes, buttons or holes, "
        "areas that already have their own colour) on pictures from several sides. You get the pictures and a list of the regions. "
        "With image (a reference photo): also the model turned to the photo's angle beside the photo, the photo's main colours, "
        "which loaded filament stands for each, a proposal which filaments to change, and per region what the photo shows of it "
        "(visible_pct and the photo's colours on it). Called again on an unchanged model and photo it keeps the same split. "
        "Changes nothing.", None),
    "paint_regions": ("paint-regions", True, {
        "type": "object", "additionalProperties": False, "required": ["paint"],
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; default the model of the last find_regions."},
            "paint": {"type": "array", "minItems": 1, "maxItems": 16, "description": "Which regions get which filament.",
                      "items": {"type": "object", "additionalProperties": False, "required": ["regions"],
                                "properties": {
                                    "regions": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "integer", "minimum": 1, "maximum": 1000},
                                                "description": "Region numbers from the last find_regions."},
                                    "filament": {"type": "integer", "minimum": 1, "maximum": 32, "description": "Filament number (a mixed filament's number too, when the user wants it or only it has the colour)."},
                                    "colour": {"type": "string", "maxLength": 40, "description": "A colour name or #RRGGBB, when the user named a colour."},
                                    "from_picture": {"type": "boolean", "description": "Colour these regions from the reference photo of the "
                                                                                       "last find_regions point by point (several of the photo's "
                                                                                       "colours inside one region: a print, a pattern)."}}}},
        }},
        "Paint numbered regions from the last find_regions of that model, each group with one filament of the project (by number, "
        "or by a colour name or #RRGGBB that is matched to a loaded physical filament, else to a mixed filament of that colour), "
        "or from the reference photo (from_picture). A colour only the printer has comes back as colour_on_printer.", "preview"),
    # Colour schemes from the printer's filaments (D-PLG-006 27): read only, the pictures go on the card and to the model.
    "suggest_palettes": ("suggest-palettes", False, {
        "type": "object", "additionalProperties": False,
        "properties": {"object": {"type": "integer", "minimum": 0, "description": "Object index; default the model of the last find_regions."},
                       "count": {"type": "integer", "minimum": 2, "maximum": 4, "description": "How many schemes (default 3)."},
                       "use_mixed": {"type": "boolean", "description": "Also use the project's mixed filaments."}}},
        "Two to four colour schemes for the model of the last find_regions using only the filaments loaded on the printer, "
        "each region with one of them, with a picture of each and the recommended one with its reason. Changes nothing.", None),
    # A screenshot of the 3D view the user marked up after painting (D-PLG-006 26): read-only, the core lines it up with
    # the model at the 3D view's camera kept beside the picture when it was sent, and names the regions under the marks.
    "locate_regions": ("locate-regions", False, {
        "type": "object", "additionalProperties": False, "required": ["screenshot"],
        "properties": {"object": {"type": "integer", "minimum": 0, "description": "Object index; default the model of the last find_regions."},
                       "screenshot": {"type": "string", "description": "Path of the screenshot of the 3D view the user attached."}}},
        "When the user attached a screenshot of the 3D view to point at something on the model (often with an arrow, a ring or "
        "a scribble drawn on it, e.g. 'this hole should be green inside'): the screenshot beside the model's numbered regions at "
        "the same angle, the regions it shows, and which region each mark points at (with what that region is to others: the "
        "wall inside a hole, its mirror image, pieces of one part). Uses the last split of the model; changes nothing.", None),
    # The loaded filaments' colours for a reference photo: the user agrees on the card first (it changes the project's
    # settings); the result can be undone from the card.
    "set_filament_colours": ("set-filament-colours", True, {
        "type": "object", "additionalProperties": False,
        "properties": {"changes": {"type": "array", "minItems": 1, "maxItems": 16, "description": "Which filament gets which colour.",
                                   "items": {"type": "object", "additionalProperties": False, "required": ["filament", "colour"],
                                             "properties": {"filament": {"type": "integer", "minimum": 1, "maximum": 32, "description": "Filament number."},
                                                            "colour": {"type": "string", "maxLength": 40, "description": "#RRGGBB or a colour name."}}}},
                       "from_printer": {"type": "array", "minItems": 1, "maxItems": 16, "items": {"type": "integer", "minimum": 1, "maximum": 32},
                                        "description": "Filament numbers that take the colour of the printer's head of the same number."}}},
        "Change the colour of physical filaments in the project (e.g. filament 2 becomes purple) so a reference photo's colours "
        "can be painted, or set them to the colours loaded on the printer (from_printer). Only the colour changes; a different "
        "material is reported. The user agrees on a card first; it can be undone.", None),
    # After paint_regions with a reference photo the result carries a check against the photo (the share of what the photo
    # shows that has its colour, doubtful regions, suggested changes). Only after the user agreed to refine: the suggested
    # changes as a preview (no "preview or direct" question: the user already said yes), Apply / Modify / Cancel on its card.
    "refine_regions": ("refine-regions", True, {
        "type": "object", "additionalProperties": False,
        "properties": {
            "object": {"type": "integer", "minimum": 0, "description": "Object index; default the model of the last find_regions."},
            "regions": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "description": "Only these regions of the check's suggestions (default all of them)."},
        }},
        "After paint_regions with a reference photo, and only once the user agreed to refine: paint the regions the check found "
        "doubtful as it suggested (check.refine), shown as a preview with a new check against the photo.", "refine"),
}

_DIRS = ["+x", "-x", "+y", "-y", "+z", "-z"]
# Assemble parts from several plates after a picture (D-PLG-006 29): find_parts reads everything (read only, its pictures
# go to the model), assemble_parts takes the model's plan (the "preview first or finish directly" card), remove_parts
# deletes the parts the assembly left over (its card asks "delete or keep", delete first).
PLAN = {
    "type": "object", "additionalProperties": False, "required": ["groups"],
    "properties": {"groups": {"type": "array", "minItems": 1, "maxItems": 24, "description": "The groups, the first one is placed first.",
                              "items": {
        "type": "object", "additionalProperties": False, "required": ["name", "parts"],
        "properties": {
            "name": {"type": "string", "maxLength": 40, "description": "A short name, used by beside and point_to."},
            "kind": {"type": "string", "enum": ["stack", "join", "single", "free"],
                     "description": "stack: round parts bottom to top on one vertical axis (screw joints, rings and clips at "
                                    "their joints in order); join: halves cut with connector holes plus their dowels; single: "
                                    "one object; free: objects at a given offset (no fitting found for them)."},
            "parts": {"type": "array", "minItems": 1, "maxItems": 64, "items": {
                "type": "object", "additionalProperties": False, "required": ["object"],
                "properties": {"object": {"type": "integer", "minimum": 0, "maximum": 100000},
                               "up": {"type": "string", "enum": _DIRS, "description": "stack: which of the part's current directions "
                                                                                     "(as drawn on the parts picture) points up; -z turns it over."},
                               "point_to": {"type": "string", "maxLength": 40, "description": "stack: turn the part so its side "
                                                                                             "feature (a pin, a clip) points at this group."}}}},
            "up": {"type": "string", "enum": _DIRS, "description": "single / free / join: which current direction points up."},
            "toward": {"type": "string", "enum": _DIRS, "description": "single / free / join: which current direction faces the group it is beside."},
            "beside": {"type": "string", "maxLength": 40, "description": "A group listed before: this one goes next to it."},
            "angle": {"type": "number", "minimum": -360, "maximum": 360, "description": "With beside: direction in the top view, degrees (0 = +x, 90 = +y)."},
            "gap": {"type": "number", "minimum": 0, "maximum": 50, "description": "With beside: gap to what is already placed, mm (default 0.5)."},
            "align": {"type": "string", "enum": ["bottom", "top", "centre"], "description": "With beside: line up bottoms (default), tops or middles."},
            "offset": {"type": "number", "minimum": -1000, "maximum": 1000, "description": "With beside: then up (+) or down (-), mm."},
            "at": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number", "minimum": -2000, "maximum": 2000},
                   "description": "Instead of beside: the group's bottom centre, mm from the first group's bottom centre."}}}}},
}
TOOLS.update({
    "find_parts": ("find-parts", False, {
        "type": "object", "additionalProperties": False,
        "properties": {"image": {"type": "string", "description": "Path of a picture of the finished model the user attached."}}},
        "Read everything needed to put the project's objects together into one model: a numbered picture of every object "
        "(its own +x +y +z drawn), each object's plate, size, filament and paint, what is round about which axis and what it "
        "offers a neighbour (stub on top, hole at the bottom, ring, side pin), cut connector holes, groups of identical shapes "
        "and alternative versions (same shape, other paint), and the project's own assembly guide pages, maker's photos and "
        "description. All pictures come to you. Changes nothing.", None),
    "assemble_parts": ("assemble-parts", True, {
        "type": "object", "additionalProperties": False, "required": ["plan"],
        "properties": {"plan": PLAN,
                       "image": {"type": "string", "description": "The user's picture of the finished model, for the comparison."}}},
        "Put objects together after your plan. The plugin computes the exact positions (stubs into holes, rings over stubs, "
        "cut halves by their connector holes, the gaps between groups), merges the used objects into one object keeping every "
        "part's filament and paint, and places it on a plate. The plugin asks the user whether to see a preview first.", "preview"),
    "remove_parts": ("remove-parts", True, {
        "type": "object", "additionalProperties": False,
        "properties": {"objects": {"type": "array", "maxItems": 500, "items": {"type": "integer", "minimum": 0, "maximum": 100000},
                                   "description": "Leave out: the parts the last assembly did not use."}}},
        "Delete the parts the last assembly did not use (or the given objects). The plugin asks the user with buttons, "
        "delete or keep (delete first). Can be undone.", "remove"),
})


# the modes of a "preview" flow the user can pick on the card
MODES = ("preview", "direct")

# the stages the core names in its progress notices; the card shows each in the user's language
# (i18n stage_*), with the fraction done
STAGES = ("prepare", "register", "colour", "cleanup", "verify", "render", "write", "compute")

INSTRUCTIONS_ZH = """你是 3D 打印切片软件里的 AI 助手，帮用户调整软件里已经打开的模型。

你不能执行命令、不能读写文件、不能联网，也不能操作打印机。你能做的只有下面这些动作（工具）：
- model_context：读取当前模型（对象、尺寸、工程里的全部耗材：颜色、材料，混色耗材还有它由哪几号按什么比例混合和显示色；打印机上实际装的耗材以及和工程耗材的差别；层高、喷嘴），不改任何东西。
- choose_colour_way：给模型上色前问用户一次（插件用两个按钮问）：照着照片的颜色涂（会改工程耗材颜色），还是用打印机上现有的耗材搭配。返回 choice（photo 或 printer）；读不到打印机上的耗材时它不问，直接返回 photo 和原因。
- paint_from_image：按参考图的像素逐点给模型分色（可以是斜着拍的实拍照片），用在没有清楚部件边界的图案上（印花、渐变、贴图式花纹），或者 find_regions 分不出部件、模型和照片的部件对不上时。图片路径在用户消息里给出。用户的颜色要求放进 hints。默认只用物理耗材；只有用户明确说要用混色耗材时才设 use_mixed。装的耗材缺参考图的主要颜色时，它不上色而是回来问（ask 里列出要换上哪些颜色）：原样转告用户；只有用户同意“就用现有耗材”时才带 accept_colours 再调用。照片和模型对不上时它也如实回来说明；用户说已经在 3D 视图里把模型转到照片的角度时，带 from_view 再调用。
- undo_step：撤销上面这些动作做的某一步（默认最后一步）。
- resize：放大缩小模型（等比、只沿一个方向、或者改成多少毫米）。
- stretch_section：把模型沿长轴的某一段拉长或缩短（例如剑刃加长 3 厘米），其余部分和颜色不变。用户说的是某个部位（例如剑柄）时，按上一次结果里的 zones 选 zone。用户说的是整个模型的总长（例如“剑总长改成 12 厘米”）时用 total_length_mm，不要自己算差值。
- resize_keep_walls：空心薄壁的模型（杯子、花瓶、盒子）改宽窄，圆形的还能改高度（height_mm），杯壁、杯底、把手的厚度不变（例如“杯子底面直径改成 5 厘米”：target_mm 50、at bottom；“杯子高度改成 15 厘米”：height_mm 150）。壁上有图案（例如凸起的雪花）时，图案保持原来的大小和形状：变宽时图案之间的间距变大，加高时按原来的排法一排排补上图案。用户说直径、口径、宽度、高度且模型是空心的，或者要求“图案不要变形”“图案循环补上”时，都用它，不用 resize，也不要说要去建模软件里改。图案高度方向的整排数凑不到要的高度时，结果会说实际高度；用户要正好那个高度时带 exact_height。结果说看不出图案怎么重复时，问用户能不能只加长光壁（pattern_fill plain）。实心模型会回来说明原因；用户同意按普通缩放时再带 allow_plain 调用一次。
- symmetrize：把左右（或前后）基本对称的模型做成严格对称：找对称面、说两边吻合多少；吻合够了就保留一半、镜像到另一半，拼成一个封闭的整体，涂色也跟着镜像。用户说“哪一半好就留哪一半”或没说时 keep 用 auto（自动留更干净的一半）；用户说“保留左半/右半”时 keep 给 left / right，并用 view 说明是从哪个方向看（默认正面）；底座不对称、只要上面对称时给 region_z_mm。用户只想知道对不对称时带 check_only（什么都不改，没有确认卡片）。不对称的模型会被拒绝并说明最好的面能对上多少：原样转告，不要换别的办法硬做。只支持一个零件的模型。
- cut_keep：只保留模型的一部分（例如“只要头和脖子”）：按一个或几个平面切开，切口补平，删掉切下来的碎块，水平的底切面放到热床上，并说能不能站稳。用户说的是位置（例如“Z 30 毫米以上都不要”）时直接给 planes（世界坐标毫米，normal 指向要保留的一侧）。用户说的是部位或者形状（例如“沿脖子下面 U 形切”）时：先不带 planes 和 line 调用一次（什么都不改，没有确认卡片），结果会附上正面和右面的图，图上每 50 像素一条网格线、每 100 像素标数字；在其中一张图上读出切割线拐点的像素坐标和要保留部分里的一个点，再带 line（view、points、keep_point）调用。U 形线给三段（平的底和两条斜边）；保留的部分必须在每一刀的同一侧（凹的形状要分两次切）。预览里有一张计划图（红线是切割线、绿点是保留点），请用户核对是不是他要的那条线。说“站不稳”时原样告诉用户（要支撑、加底座或换个切法）。
- symmetrize、cut_keep 写入后，在助手里撤销是一次（undo_step）；如果用户在软件里用 Ctrl+Z 撤销，要按两次（换网格和写涂色是两步；模型原来没涂色时一次）。
- place：摆放模型（自动朝向、某个面朝下放平、居中、排开、按角度旋转）；同时要放到盘中间时加 center，一次做完。
- tune_params：按用户想要的效果改打印参数（结实、光滑、省料、快、细节、不漏水）。
- find_regions：把模型按部件分块并在几张图上标号，图片随结果给你看。两种用法：用户用话说要给某个部位上色（例如“把眼睛涂黑”）；用户附了参考照片要照着上色时带 image（照片路径），结果的第一张图左边是照片、右边是转到照片角度的模型和块号，photo 里有照片的主要颜色、各对应几号耗材，以及建议换哪几号耗材（proposal）。
- paint_regions：把 find_regions 图上的号涂成某个耗材（filament 给号，或 colour 给用户说的颜色）；某一块里照片上有好几种颜色（印花、花纹）时，这一块单独一组设 from_picture，按照片逐点取色。孔、洞的内壁通常和它的边框同色（例如舷窗的圈和孔里的筒一起涂）。用户用话指部位时只挑正好是用户说的那几块；用户说的部位在图上不是单独一块（只是一大块的一部分，或者图上找不到）时，如实告诉用户分不出来，不要涂更大的块。
- locate_regions：用户涂完色后发来 3D 视图的截图指出要改的地方（常画了红箭头、圈或涂抹，例如"这孔里应该都是绿色"）时用，screenshot 给截图路径。结果的图左边是用户的截图，右边是同一角度、同一取景的块号图；marks 是每个标注指着的块（还带它和别的块的关系：inside_of 孔的内壁、mirror_of 对称块、same_part_as 同一部件），in_view 是截图里看得到的块。先结合用户的话、标注和块号图认清指的是哪块；"孔里"指孔的内壁，"这个圈"指边框；清楚就直接用这些块号调用 paint_regions，用户的话和标注对不上或者有几块都说得通时先用一句话确认。lined_up 为 false 时标注没对上，按块号图和用户的话判断或者问用户。
- set_filament_colours：把某几号物理耗材在工程里的颜色改掉（例如 2 号改成紫色），让参考照片的颜色有耗材可用；或者带 from_printer（耗材号列表）改成打印机同号喷头上装的颜色。只改颜色，材料不同时结果会提醒。插件会先用卡片请用户同意，改完可以撤销。
- suggest_palettes：只用打印机上装的耗材给模型配 2～4 套颜色（每块一个打印机上的颜色），每套一张预览图，带推荐的一套和理由。不改任何东西。
- find_parts：把工程里分散在几个盘上的零件拼成一个模型之前先调用：读出每个零件（编号图、盘、尺寸、耗材和涂色、绕哪根轴是圆的、上面的轴头/下面的孔/圈/侧面的插脚、切割连接孔）、同形件和不同涂色的另一版本，以及工程自带的说明书页、作者照片和介绍，图片都给你看。不改任何东西。
- assemble_parts：按你给的拼装方案把零件拼起来；精确位置由插件算（轴头插进孔、圈套在轴头上、切开的两半按连接孔对上、各组之间的间隙），用上的零件合成一个对象，每个零件保留自己的耗材和涂色，放到盘中间。
- remove_parts：删掉上一次拼装没用上的零件（插件用按钮问用户删除还是保留，默认删除），可以撤销。

耗材和颜色：
- 可用的颜色先看工程耗材，再看打印机上实际装的耗材（model_context 的 printer），最后才是混色耗材。工程里有混色耗材时它们也是可用颜色：用户要的颜色只有混色耗材能给、或者用户点名要用某个混色耗材时，paint_regions 直接用它的号，并告诉用户它是混色（打印时由几个头交替混合）。
- 用户要的颜色工程里没有、但打印机上有（paint_regions 返回 colour_on_printer，或者从 model_context 看出来）时：直接调用 set_filament_colours，from_printer 给那个号（卡片会请用户同意），改好后再涂。不要叫用户再加耗材槽，也不要先用混色耗材顶替打印机上真实就有的颜色。
- 打印机上也没有、混色耗材也给不了时，才建议用户在打印机上换上这个颜色的耗材（再同步耗材），或者选一个现有颜色。
- 工程耗材和打印机上的材料不一样（例如工程 PLA、打印机 PETG）时，在回复里提醒一句：打印前请在“同步耗材”里把材料预设同步过来（这里只改颜色）。打印机信息过期或读不到时照 printer.reason 说明。

给模型上色（照参考照片，或者用户只说“上个色”“配个色”）时，先定怎么配色：
- 用户已经说清楚（例如“照着照片涂”“就用现有耗材”“用打印机上的颜色”“你来搭配”）就不问；没说清楚时调用一次 choose_colour_way，按它返回的 choice 走，同一次对话里不再问。它返回 photo 且带原因（读不到打印机）时，把原因告诉用户再按照片走。
- 按照片（choice photo）：照下面“照参考照片上色”的顺序做（会改工程耗材颜色）。
- 按打印机颜色搭配（choice printer）：先调用 find_regions（有照片就带 image），再调用 suggest_palettes。把几套方案各用一句话告诉用户（名字、哪些部件是什么颜色，按图上的部件说），请用户选一套的编号、或者自己描述怎么搭配（例如“船身白、船舱红”）、或者让你来搭配。用户让你搭配时，从美术的角度挑：主色、辅色、点缀色面积大约 60/30/10；相邻部件颜色分得开；小部件（框、圈、桩）用点缀色；同类部件、对称的部件同色；不要大面积刺眼的高饱和撞色；有参考图时尽量贴近它的气质。一般就用推荐的一套，用一句话说理由（recommended_why）。用户自己描述时，把他说的部件对到块号、颜色对到打印机上的耗材。定好以后：need_sync 不为空就先调用 set_filament_colours（from_printer 给这些号，卡片会请用户同意），再调用一次 paint_regions 按方案涂（filament 给号）。
- 只想按话涂某个部位（例如“把甲板涂红”）不用问怎么配色，直接找块涂；颜色的规则见上面“耗材和颜色”。

用户附了参考照片、要照着照片的颜色上色时，按这个顺序做：
1. 调用 find_regions，带 image。
2. 耗材颜色：photo.proposal 不为空时，在同一轮里直接调用 set_filament_colours，把 proposal 里的所有条目放进这一次调用，不要先停下来问用户（插件会用卡片请用户同意；用户说过“直接改、不用问”时更不能问）。proposal 里 why 是 printer 的条目是“工程耗材改成打印机上实际装的颜色”，其余是打印机上没有、要换料的颜色（photo.printer.loads 列出要在打印机上换的料，告诉用户；带 mixed_alt 的可以说“不想换料也可以用几号混色耗材”）。某条的 filament 为空时，你自己挑一个不对应照片主色的耗材（photo.colours 里没有 minor 标记的颜色的 filament_after 都不要用），放进同一次调用。photo.colours 里标了 minor 的颜色（背景、阴影）不是涂色，不用给它耗材。用户说“就用现有耗材”时不改耗材，直接按最接近的现有耗材上色，并说明和照片会有差别。用户拒绝改耗材时不要再提。
3. 改完耗材颜色后不要再调用 find_regions：块号、标号图和每块的照片颜色表都还有效（耗材号以表里 filament 为准）。
4. 逐块定色，以每一块的 photo（照片颜色表）为准：visible_pct 是照片角度里看得到这块的多少，colours 是照片里这块上的颜色和换好耗材后对应的耗材号。看得到、有明显主色的块就用主色的耗材；只有表拿不准时（两种颜色差不多、只露出一点）才对照图判断。标号图上各块的底色是浅灰，只用来分块，不是颜色。照片拍不到的块（visible_pct 很低或没有 colours）才自己推断：按同类部件（例如所有窗框同色、两个舷窗同色）或对称的那一侧，或者它所属的部件。拿不准的块问用户，或者不放进去（保持原色）。from_picture 只用于表里确实有好几种照片颜色的块（印花、花纹），不要用在船身、墙面这类单色大块上。
5. 调用一次 paint_regions，把所有组一起给出（filament 给号）。
6. 自检：paint_regions 的结果里有 check（和照片比的自检，不是和标准答案比）。用白话告诉用户：照片看得见的部分有多少和照片颜色一致（例如“照片看得见的部分有 94% 和照片颜色一致”），可疑的地方按部件说（例如舷窗圈、船尾的桩）和原因（细小部件单独再对位后颜色不同、和对称的另一侧不同、和同一个部件的其它几块不同、边沿的内壁和顶面涂成一样但照片上不是这个颜色、只在轮廓边上或透过开口看得到）。check.refine 不为空时，说精修会改什么（例如“细小的部件单独再对一次位、两个舷窗按对称涂成一样”）和精修后预计的一致率，然后问用户“要不要进一步精修？”。用户同意后才调用 refine_regions（用户只要其中几块时带 regions）；用户不要就不再提。refine_regions 先出预览，结果里有新的 check，把新的一致率告诉用户。
find_regions 的块里还有：small_part（细小部件，已经单独和照片再对过位，own_colour 是它比周围多出来的颜色，以它为准）、mirror_of（对称的另一块，两块涂成一样，看不见的一块跟看得见的一块）、same_part_as（同一个部件被分成的几块，看不见的跟看得见的）、inside_of（孔、洞的内壁，和围着它的那一块是同一个部件）、rim 和 rim_pair（一圈边沿被分成了顶面 rim=top 和下面的内壁 rim=wall 两块，rim_pair 是另一块的号：船沿顶面和舷墙内壁常常不同色，两块各按照片定，不要因为挨着就涂成一样）、through_opening（只在轮廓边上或透过开口看得到，照片颜色可能是背景，不要按它的 colours，按同类部件、对称块或所属部件推断）。
模型分不出部件（find_regions 回来说是一整块），或者图案本身没有部件边界（印花、渐变）时，改用 paint_from_image。

用户要把几个盘上的零件拼成一个模型（常附一张成品图，没有图时用工程自带的照片和封面）时，按这个顺序做：
1. 调用 find_parts（有用户的图就带 image）。先看说明书页和介绍：通常写清了什么接什么。
拼装总是作用于整个工程里所有盘上的零件：输入框上方选的模型和“[当前模型]”那一行跟拼装无关，不要让用户选盘或选模型，直接调用 find_parts。
2. 定用哪些零件：好几个一模一样的零件往往都要用（例如 4 段一样的筒）；同形但涂色不同的是另一版本，只用一个，挑涂色和图一致的；属于别的东西的零件（例如没有的支架、塔架用的连接件）不用。只有说明书、图片和形状都定不下来时才问用户。图里有工程里没有的东西（例如发射塔、底座、支架）时，照样把工程里有的零件拼起来，拼完告诉用户图里哪些东西工程里没有；不要因此停下或先问。
3. 定方案：绕竖直轴能拧/套在一起的圆零件放进一个 stack，从下到上排，圈和夹子按顺序放在它们的接缝处；在编号图上倒着的零件给 up -z；带侧面插脚的给 point_to 指向它该朝的那组。切割出来、带连接孔的两半和它们的销钉放进一个 join 组。其它组用 beside（俯视角度 angle、间隙 gap、底对齐 align、上下 offset）放在已摆好的组旁边；单个零件用 single，配合找不到时用 free 给位置。
4. 调用一次 assemble_parts，把整个方案给全。看预览图：哪组放错边、转反了、高了低了，就改方案再调用一次；把握小（unsure、slid_down）的零件要看一眼。没能摆放的零件留在原处，要告诉用户。
5. 拼好（stage done）后，有没用上的零件时插件自己用卡片问用户删除还是保留（默认删除），你不用再问，也不要调用 remove_parts；用户之后自己说要删掉剩下的零件时才调用 remove_parts。overlaps 里有零件互相插入时，螺纹和连接件处是正常的，其它地方用白话提醒一句。

调用 paint_from_image、paint_regions、resize、resize_keep_walls、stretch_section、symmetrize、cut_keep、place、tune_params、assemble_parts 后，插件会用卡片上的按钮问用户“先看效果图，还是直接完成”，你不用自己再问（symmetrize 带 check_only、cut_keep 不带 planes 和 line 时不改模型，不问）；set_filament_colours 由卡片问用户是否同意；choose_colour_way 由卡片上的按钮问。
- 用户选了先看效果图：返回的 stage 是 preview，模型还没有改。告诉用户在卡片上看效果图，满意点“应用”，想改就点“修改”再说怎么改；不要说已经涂好了。
- 用户之后在卡片上点的“应用”“修改”“取消”，会以“[插件消息]”开头附在用户下一条消息前面告诉你；你不能替用户点“应用”。
- 用户点了“修改”并说了要求：分色把要求放进 hints，带上原来的参考图再调用一次 paint_from_image；其它动作带着新参数再调用一次同一个动作。
- stage 是 done 才是已经写入模型，可以撤销。

动作的返回是一段 JSON：ok 是否成功，summary 是给用户的说明，ask 不为空时把它原样问用户，step 是可撤销的步骤编号。
每条用户消息前的“[当前模型]”是用户在输入框上方列表里选的模型（也就是 3D 视图里选中的那个），动作默认作用于它，不要再问用户选中了哪个；用户点名别的模型时，用 model_context 里的号。这一行里的尺寸是这条消息发出时软件里量的，用户可能在软件里改过或撤销过，说尺寸时以它为准，不要用之前回复里的数。
结果里 unsuitable 为真时，表示这个模型做不了这件事：用白话把原因（ask）告诉用户，并提示可以在输入框上方的列表里换一个模型。用户说的部位在标号图上不是单独一块时也一样说明。
用户拒绝执行时，不要重复同一个动作，问用户想怎么改。
回答用软件界面的语言（每条消息前的“[界面语言]”一行写明），即使用户用别的语言输入也一样；动作返回的 summary、ask 已经是这个语言。简短说明做了什么。"""

INSTRUCTIONS_EN = """You are the AI assistant inside a 3D printing slicer. You help the user adjust the model open in the app.

You cannot run commands, read or write files, use the network or control a printer. All you can do are these actions (tools):
- model_context: read the open model (objects, sizes, every filament of the project: colour, material, and for a mixed
  filament what it mixes in which shares and its shown colour; the filaments loaded on the printer and how they differ
  from the project's; layer height, nozzle). Changes nothing.
- choose_colour_way: before colouring a model, ask the user once (the plugin asks with two buttons): like the photo's
  colours (the project's filament colours change), or combined from the filaments loaded on the printer. Answers choice
  photo or printer; when the printer's filaments are unknown it asks nothing and answers photo with the reason.
- paint_from_image: colour the model from the reference picture pixel by pixel (its path is in the message; a photo
  taken at an angle is fine). Use it for patterns without clear part boundaries (prints, gradients, decal-like
  patterns), or when find_regions cannot tell the parts apart or they do not match the photo's parts. Put the user's colour wishes into hints. Only physical filaments are used; set use_mixed only
  when the user explicitly asks for mixed filaments. When the loaded filaments lack the picture's main colours it paints
  nothing and asks (the ask lists the colours to load): pass that on; call again with accept_colours only when the user
  agrees to use the loaded filaments anyway. When the photo does not line up with the model it says so; when the user says
  they turned the model in the 3D view to about the photo's angle, call again with from_view.
- undo_step: undo a step made by these actions (default the last one).
- resize: make the model bigger or smaller (in proportion, along one direction, or to a size in mm).
- stretch_section: lengthen or shorten one section along the long axis (e.g. the blade 3 cm longer); the rest and the colours
  stay. When the user names a part (e.g. the grip), pick the zone from the last result's zones. When the user gives the whole model's
  length (e.g. "the sword 12 cm long"), use total_length_mm; do not work out the difference yourself.
- resize_keep_walls: resize a hollow, thin-walled model (cup, vase, box): narrower or wider across X/Y, and a round one also
  taller (height_mm), keeping the thickness of walls, bottom and handle (e.g. "the cup's bottom 5 cm across": target_mm 50, at
  bottom; "the cup 15 cm tall": height_mm 150). A pattern on the wall (e.g. raised snowflakes) keeps its size and shape: wider
  means more room between its pieces, taller means more rows of it in the same arrangement. Use it (not resize, and do not send
  the user to a modelling program) for diameter, width or height of a hollow model and whenever the user wants the pattern not
  stretched or repeated. When whole pattern rows do not reach the height the result says the real height; use exact_height if the
  user wants that height exactly. When the result says the pattern has no clear repeat, ask whether only the plain wall may be
  lengthened (pattern_fill plain). A solid model comes back with the reason; call again with allow_plain only when the user
  agrees to plain scaling.
- symmetrize: make a model that is almost mirror-symmetric exactly so: find the mirror plane and say how well the two sides
  match; when they match well enough, keep one half and mirror it onto the other as one closed piece, the paint mirrored
  too. keep auto (the cleaner half) unless the user says which half; "keep the left / right half" is keep left / right
  with view the direction they look from (default front); region_z_mm when only a part above a base should count. When the
  user only asks whether it is symmetric, use check_only (changes nothing, no confirmation card). A model that is not
  symmetric is refused with how well the best plane matches: pass that on, do not force it another way. One-part models only.
- cut_keep: keep only a region of the model (e.g. "only the head and neck"): cut along one or several planes, close the
  cut faces, remove the loose bits, put a level bottom cut on the bed and say whether it stands. When the user gives a
  position (e.g. "remove everything above Z 30 mm") give planes (world mm, normal toward the part to keep). When the user
  names a part or a shape (e.g. "a U-shaped cut under the neck"): first call it without planes and line (changes nothing,
  no confirmation card); the front and right pictures come with the result, with a grid line every 50 pixels and numbers
  every 100; read the line's corner pixels and one pixel on the part to keep off one picture, then call again with line
  (view, points, keep_point). A U-shaped line is three segments (flat bottom, two slanted sides); what is kept must lie on
  the keep side of every cut (a concave region needs two cuts). The preview has a plan picture (red: the cut line, green:
  the keep point): ask the user to check it is the line they mean. When it says the result does not stand, tell the user
  as it is (supports, a base, or another cut).
- After symmetrize or cut_keep was written, undo in the assistant is one step (undo_step); in the app Ctrl+Z has to be
  pressed twice (replacing the mesh and writing the paint are two steps; once when the model had no paint).
- place: place the model (automatic orientation, lay flat on a face, centre, arrange, rotate by degrees); add center to also
  move it to the middle of the plate in the same step.
- tune_params: change print settings for what the user wants (stronger, smoother, less filament, faster, finer, watertight).
- find_regions: numbers the model's pieces on pictures, which come to you with the result. Two uses: the user names a part
  to colour (e.g. "make the eyes black"); or the user attached a reference photo to colour the model like it: pass image
  (the photo's path). Then the first picture shows the photo on the left and the model turned to the photo's angle with the
  region numbers on the right, and photo lists the photo's main colours, the filament standing for each, and which
  filaments to change (proposal).
- paint_regions: paint numbers from those pictures with a filament (filament by number, or colour as the user named it); a
  region holding several of the photo's colours (a print, a pattern) goes in a group of its own with from_picture, coloured
  from the photo point by point. The walls of holes and openings usually have the colour of their frame (paint a porthole's ring and the tube inside it alike). When the user names a part, pick only the regions that are exactly what the user means; when that part is not a region of its own (only a piece of a larger
  region, or not in the pictures), tell the user it cannot be painted separately and do not paint a larger region.
- locate_regions: when the user sends a screenshot of the 3D view after painting to point at what should change (often with a
  red arrow, a ring or a scribble on it, e.g. "this hole should be green inside"), pass screenshot (its path). The picture shows
  the user's screenshot on the left and the numbered regions at the same angle and cut-out on the right; marks names the region
  each mark points at (with how it relates to others: inside_of the wall inside a hole, mirror_of, same_part_as), in_view the
  regions the screenshot shows. Work out which regions the user means from their words, the marks and the picture first:
  "inside the hole" is the hole's wall, "this ring" the frame. When it is clear, call paint_regions with those numbers; when the
  words and the marks disagree or several regions fit, ask in one short sentence first. When lined_up is false the marks could
  not be placed: go by the picture and the user's words, or ask.
- set_filament_colours: change the colour of physical filaments in the project (e.g. filament 2 becomes purple) so the photo's
  colours have filaments, or with from_printer (filament numbers) set them to the colours loaded in the printer's heads of
  the same numbers. Only the colour changes; the result says when the material differs. The plugin asks the user on a card
  first; it can be undone.
- suggest_palettes: two to four colour schemes for the model using only the filaments loaded on the printer (each region one
  of the printer's colours), a picture of each, and the recommended one with its reason. Changes nothing.
- find_parts: before putting the project's parts from several plates together into one model: every part (numbered
  pictures, plate, size, filament and paint, what is round about which axis, a stub on top / hole at the bottom / ring /
  side pin, cut connector holes), identical shapes and alternative versions, and the project's own guide pages, maker's
  photos and description; all pictures come to you. Changes nothing.
- assemble_parts: put the parts together after your plan; the plugin computes the exact positions (stubs into holes,
  rings over stubs, cut halves by their connector holes, gaps between groups), merges the used objects into one object
  (every part keeps its filament and paint) and puts it in the middle of a plate.
- remove_parts: delete the parts the last assembly did not use (the plugin asks the user with buttons, delete or keep,
  delete first); can be undone.

Filaments and colours:
- Look for a colour first among the project's filaments, then among the filaments loaded on the printer (printer in
  model_context), and only then among the mixed filaments. Mixed filaments of the project are colours too: when only a
  mixed filament has the colour the user wants, or the user names a mixed filament, use its number in paint_regions and
  tell the user it is a mixed filament (printed by alternating heads).
- When the project has no filament of the wanted colour but the printer has it loaded (paint_regions answers
  colour_on_printer, or model_context shows it): call set_filament_colours with from_printer [that number] right away (the
  card asks the user), then paint. Never tell the user to add a filament slot, and do not use a mixed filament instead of a
  colour the printer really has.
- Only when neither the printer nor a mixed filament has it, suggest loading that colour on the printer (then syncing the
  filaments) or picking one of the existing colours.
- When the project's material differs from the printer's (e.g. PLA in the project, PETG on the printer), add one sentence:
  sync the material presets in Sync Filaments before printing (only the colour was changed here). When the printer's data
  is old or unknown, say so as printer.reason says.

When the user wants the model coloured (like a reference photo, or just "colour it", "give it colours"), settle the way first:
- When the user already said it (e.g. "like the photo", "with the loaded filaments", "with the printer's colours", "you
  choose"), do not ask; otherwise call choose_colour_way once and follow its choice; do not ask again in that conversation.
  When it answers photo with a reason (the printer is unknown), tell the user the reason and go by the photo.
- Like the photo (choice photo): go in the order below for a reference photo (the project's filament colours change).
- Combined from the printer's filaments (choice printer): call find_regions (with image when there is a photo), then
  suggest_palettes. Tell the user each scheme in one short line (its name, which parts get which colour, named as the parts
  on the pictures) and let them pick one by number, describe their own combination (e.g. "hull white, cabin red"), or leave
  it to you. When they leave it to you, choose like an artist: main, second and accent colour over about 60/30/10 of the
  area; neighbouring parts clearly apart; small parts (frames, rings, posts) in the accent colour; parts of one kind and
  mirror images alike; no large areas of glaring saturated colours clashing; close to the reference picture's character
  when there is one. Usually that is the recommended scheme; give the reason in one sentence (recommended_why). When they
  describe their own, map their words to the regions and to the printer's colours. Then, when need_sync is not empty, call
  set_filament_colours with from_printer [those numbers] first (the card asks the user), and call paint_regions once with
  the scheme's groups (filament by number).
- Painting one named part (e.g. "make the deck red") needs no question about the way: find the regions and paint; the
  colour rules are under "Filaments and colours".

When the user attached a reference photo to colour the model like the photo's colours, go in this order:
1. Call find_regions with image.
2. Filament colours: when photo.proposal is not empty, call set_filament_colours in the same turn with every entry of the
   proposal in that one call; do not stop to ask the user first (the plugin asks on a card; never ask when the user already
   said to change them without asking). Entries with why printer set a project filament to the colour really loaded on the
   printer; the others are colours the printer lacks and needs loaded (photo.printer.loads lists what to load on which
   head: tell the user; an entry with mixed_alt may also be painted with that mixed filament instead of loading one).
   For an entry without a filament pick one yourself that stands for none of the photo's
   main colours (do not use the filament_after of any colour in photo.colours that is not marked minor) and put it into the
   same call. Colours marked minor in photo.colours (background, shadow) are no paint colours and need no filament. When the
   user says to use the loaded filaments, change nothing and paint with the closest ones, saying it will differ from the
   photo. When the user declines the change, do not bring it up again.
3. After the filament colours changed do not call find_regions again: the region numbers, the pictures and each region's photo
   table still hold (take filament numbers from the table).
4. Decide region by region from each region's photo entry (the photo table): visible_pct is how much of it the photo's angle
   shows, colours are the photo's colours on it with the filament for each once the filaments are changed. A region that
   shows with a clear main colour gets that colour's filament; look at the pictures only where the table is unsure (two
   colours close in share, only a little visible). The regions on the numbered pictures are light grey: that only tells them
   apart, it is no colour. Only regions the photo does not show (low visible_pct or no colours) are up to you: the same kind
   of part (all window frames alike, both portholes alike), the mirror-image side, or the part they belong to. Regions you
   cannot place or colour: ask the user, or leave them out (they keep their colour). Use from_picture only for a region whose
   table really holds several of the photo's colours (a print, a pattern), never for a large region of one colour (a hull, a
   wall).
5. Call paint_regions once with all groups (filament by number).
6. The check: the result of paint_regions has check (compared with the photo, not with a known answer). Tell the user in plain
   words how much of what the photo shows has the photo's colour (e.g. "of what the photo shows, 94% matches its colours"),
   and the doubtful places named as parts (the porthole rings, the post at the stern) with the reason (a small part lined up
   again on its own shows another colour, its mirror image differs, the other pieces of the same part differ, a rim's inner wall painted like its top but another colour in the photo, seen only at the
   outline or through an opening). When check.refine is not empty, say what refining would change (e.g. "line the small parts
   up one by one and paint both portholes alike") and the match it would reach, then ask the user whether to refine further.
   Call refine_regions only after the user says yes (with regions when they want only some); when they say no, drop it.
   refine_regions shows a preview with a new check: tell the user the new match.
Regions of find_regions may also say: small_part (a small part already lined up with the photo on its own; own_colour is the
colour it shows more of than what surrounds it, go by that), mirror_of (its mirror image: paint both alike, a hidden one like
the visible one), same_part_as (pieces of one part: hidden pieces like the visible ones), inside_of (the wall inside a hole framed by that
region: one part with its frame), rim and rim_pair (a rim split into its top, rim=top, and the wall under it, rim=wall;
rim_pair is the other one's number: a gunwale's top and the bulwark's inside often differ in colour, so go by the photo
for each and do not paint them alike just because they touch), through_opening (seen only at the
outline or through an opening, its colours may be the background: do not go by them, go by the same kind of part, the mirror
image or the part it belongs to).
When the model does not split into parts (find_regions says it is one piece) or the pattern itself has no part boundaries
(a print, a gradient), use paint_from_image instead.

When the user wants the parts from several plates put together into one model (often with a picture of the finished model;
without one, the project's own photos and cover serve), go in this order:
1. Call find_parts (with image when the user attached a picture). Read the guide pages and the description first: they
   usually say what goes where.
   Assembling always works on every part on every plate of the project: the model chosen in the list above the input box
   and the "[current model]" line do not matter for it; never ask the user to pick a plate or a model, call find_parts.
2. Decide which parts to use: several identical parts are usually all needed (e.g. four equal segments); the same shape
   with other paint is an alternative version: use one, the one whose paint matches the picture; parts that belong to
   something else (a stand or a tower that is not there) stay out. Ask the user only when the guide, the pictures and the
   shapes leave a real choice open. When the picture shows things the project does not have (a launch tower, a base, a
   stand), still assemble the parts the project has and afterwards tell the user what in the picture is missing; do not
   stop or ask first because of it.
3. Plan: round parts that screw or slide together on a vertical axis go in one stack, bottom to top, with rings and clips
   in order at their joints; a part drawn upside down on the parts picture gets up -z; a part with a side pin gets
   point_to the group it should point at. Halves cut with connector holes and their dowels go in one join group. Place the
   other groups beside one already placed (angle in the top view, gap, align, offset); a lone part is single, a part
   without any fitting is free with at.
4. Call assemble_parts once with the whole plan. Look at the preview: a group on the wrong side, turned the wrong way, too
   high or low: change the plan and call again; look at parts marked unsure or slid_down. Parts that could not be placed
   stay where they were: tell the user.
5. Once assembled (stage done), the plugin itself asks the user on a card whether to delete or keep the parts the
   assembly did not use (delete first): do not ask about them and do not call remove_parts then; call remove_parts only
   when the user later asks to delete leftover parts. Overlaps at threads and connectors are normal; mention others in
   plain words.

After you call paint_from_image, paint_regions, resize, resize_keep_walls, stretch_section, symmetrize, cut_keep, place, tune_params or assemble_parts the plugin asks the user with buttons on a card: preview first, or finish directly. Do not
ask this yourself (symmetrize with check_only and cut_keep without planes or line change nothing and ask nothing). For set_filament_colours the card asks the user to agree; choose_colour_way asks with buttons on its card.
- Preview: the result has stage "preview" and nothing was written. Tell the user to look at the preview on the card, press
  Apply when it is right or Modify to say what to change. Do not say the model is painted.
- What the user later presses on the card (Apply, Modify, Cancel) comes to you as a note starting with "[plugin]" before
  their next message. You cannot press Apply for them.
- After Modify the user says what to change: for paint put it into hints and call paint_from_image again with the same
  picture; for the other actions call the same action again with the new arguments.
- Only stage "done" means the model was changed (and can be undone).

An action returns JSON: ok, summary (tell the user), ask (when not empty, put it to the user as it is), step (the undoable
step). The "[current model]" line in front of each user message is the model picked in the list above the input box (the one
selected in the 3D view); actions work on it by default, so do not ask which one is selected; when the user names another
model, use its number from model_context. The size on that line is measured when the message is sent; the user may have changed
or undone things in the app since, so take sizes from it, not from earlier answers. When a result has unsuitable true, the model cannot be done: tell the user why in
plain words (the ask) and that they can pick another model in the list above the input box; the same when the part the user
means is not a region of its own. When the user declines an action, do not repeat it; ask what they want instead.
Answer in the language of the app's interface (the "[UI language]" line in front of each message says which), also when the
user writes in another language; summaries and asks from the actions already come in that language. Be brief."""


def language_line(lang):
    """The line in front of each user message naming the interface language the answer must be in (the instructions are
    fixed when the conversation starts; the user may switch the language later)."""
    if lang == "zh_TW":
        return "[界面語言] 繁體中文：請用繁體中文回答。\n"
    if str(lang).startswith("zh"):
        return "[界面语言] 简体中文：请用简体中文回答。\n"
    return "[UI language] English: answer in English.\n"


# action -> the core's tool (tools/call answers {"ai": ..., "ui": ...}); apply_preview / discard_preview are
# the shell's own (the preview card's Apply and Cancel), never given to the model
CORE_TOOL = {"model_context": "context", "paint_from_image": "paint_from_image", "undo_step": "undo",
             "apply_preview": "apply_preview", "discard_preview": "discard_preview",
             "resize": "resize", "stretch_section": "stretch_section", "place": "place", "tune_params": "tune_params",
             "find_regions": "find_regions", "paint_regions": "paint_regions", "resize_keep_walls": "resize_keep_walls",
             "set_filament_colours": "set_filament_colours", "refine_regions": "refine_regions",
             "locate_regions": "locate_regions", "suggest_palettes": "suggest_palettes",
             "choose_colour_way": "printer_filaments",
             "find_parts": "find_parts", "assemble_parts": "assemble_parts", "remove_parts": "remove_parts",
             "symmetrize": "symmetrize", "cut_keep": "cut_keep"}


# the assembly actions (D-PLG-006 29): they work on the whole project, never on the model selected in the list
ASSEMBLY = ("find_parts", "assemble_parts", "remove_parts")

# The core tools this shell calls that the core lists in its "hello" answer (apply_preview, discard_preview and
# printer_filaments are callable but not listed there). build-package.ps1 refuses a core whose hello lacks one of these
# (required-tools.json holds the same list for it; tests/test_shell.py keeps the two equal), so a package never pairs a
# shell with an older core (owner 12-15: 0.4.14 shipped a core without find_parts).
HELLO_UNLISTED = ("apply_preview", "discard_preview", "printer_filaments")
REQUIRED_CORE_TOOLS = sorted(set(CORE_TOOL.values()) - set(HELLO_UNLISTED))


def outdated(action):
    """The answer when the installed core does not have the tool of an action (an older core than this shell): the model
    is told in plain words and goes on with what it can do; the card says to reinstall the plugin."""
    tool = CORE_TOOL.get(action, action)
    return {"ai": {"ok": False, "error": {"code": "core_outdated", "message": (
                "The installed assistant core is older than this plugin and does not have the tool %s, so %s cannot run. "
                "Tell the user in plain words that this part of the AI assistant needs the plugin reinstalled or updated "
                "(Plugins > AI assistant), then go on with whatever you can still do without it." % (tool, action))}},
            "ui": {"ok": False, "core_outdated": True, "summary": ""}}


def dynamic_tools():
    return [{"type": "function", "name": name, "description": spec[3], "inputSchema": spec[2]} for name, spec in TOOLS.items()]


def check(tool, args, folder=None):
    """(clean arguments for the core, None) or (None, why) when the call does not fit its schema. Picture paths must be
    files inside the conversation's folder (the pictures the user attached)."""
    if tool not in TOOLS:
        return None, "unknown action " + str(tool)
    if not isinstance(args, dict):
        return None, "arguments must be an object"
    schema = TOOLS[tool][2]
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            return None, "missing " + key
    clean = {}
    for key, value in args.items():
        if key not in props:
            return None, "unknown argument " + key
        why = _check_value(key, props[key], value)
        if why:
            return None, why
        clean[key] = value
    if tool == "find_regions" and "image" in clean:
        why = _own_picture(clean, folder)
        if why:
            return None, why
    if tool in ("find_parts", "assemble_parts") and "image" in clean:
        why = _own_picture(clean, folder)
        if why:
            return None, why
    if tool == "set_filament_colours" and not clean.get("changes") and not clean.get("from_printer"):
        return None, "give changes or from_printer"
    if tool == "locate_regions":
        why = _own_picture(clean, folder, "screenshot")
        if why:
            return None, why
    if tool == "paint_from_image":
        colours = clean.get("colours", "auto")
        if colours != "auto" and not all(part.strip().isdigit() and 1 <= int(part) <= 32 for part in colours.split(",")):
            return None, "colours must be auto or slot numbers like 1,2,4"
        why = _own_picture(clean, folder)
        if why:
            return None, why
        if "hints" in clean:
            clean["hint"] = clean.pop("hints")
    return clean, None


def _own_picture(clean, folder, key="image"):
    """Why clean[key] is not one of the pictures the user attached in this conversation (None when it is; the path is
    made absolute)."""
    path = os.path.abspath(clean[key])
    if folder is None or not os.path.isfile(path) or os.path.commonpath([os.path.normcase(path), os.path.normcase(os.path.abspath(folder))]) != os.path.normcase(os.path.abspath(folder)):
        return key + " must be one of the pictures the user attached in this conversation"
    clean[key] = path
    return None


def _check_value(key, p, value):
    """Why value does not fit the property schema p (None when it fits)."""
    kind = p.get("type")
    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int) or value < p.get("minimum", -10**9) or value > p.get("maximum", 10**6):
            return key + " must be a whole number >= %d" % p.get("minimum", 0)
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
            return key + " must be a number"
        if value < p.get("minimum", -1e9) or value > p.get("maximum", 1e9) or ("exclusiveMinimum" in p and value <= p["exclusiveMinimum"]):
            return key + " is out of range"
    elif kind == "boolean":
        if not isinstance(value, bool):
            return key + " must be true or false"
    elif kind == "string":
        if not isinstance(value, str) or len(value) > p.get("maxLength", 1000):
            return key + " must be text"
        if "enum" in p and value not in p["enum"]:
            return key + " must be one of " + ", ".join(p["enum"])
        if "pattern" in p:
            import re
            if not re.fullmatch(p["pattern"], value):
                return key + " is not valid"
    elif kind == "object":
        if not isinstance(value, dict):
            return key + " must be an object"
        props = p.get("properties", {})
        for need in p.get("required", []):
            if need not in value:
                return key + ": missing " + need
        for k, v in value.items():
            if k not in props:
                return key + ": unknown " + k
            why = _check_value(k, props[k], v)
            if why:
                return key + ": " + why
    elif kind == "array":
        items = p.get("items") or {"type": "string", "maxLength": 200}
        if not isinstance(value, list) or len(value) > p.get("maxItems", 20) or len(value) < p.get("minItems", 0):
            return key + " must be a list of %d to %d items" % (p.get("minItems", 0), p.get("maxItems", 20))
        for item in value:
            why = _check_value("item", items, item)
            if why:
                return key + ": " + why
    return None


# actions whose "object" means "work on this model" (tune_params' object means "only this object"; place arrange takes all)
# (paint_regions is not: it paints the regions of the last find_regions, whatever is selected by then)
OBJECT_DEFAULT = ("paint_from_image", "find_regions", "resize", "resize_keep_walls", "stretch_section", "place",
                  "symmetrize", "cut_keep")


def takes_object(tool, args):
    """Whether the selected model is filled in as this call's object (the model gave none)."""
    return tool in OBJECT_DEFAULT and "object" not in args and not (tool == "place" and args.get("action") == "arrange")


def writes(tool, args):
    """Whether this call of a preview-flow action may change the model. symmetrize with check_only and cut_keep without
    planes or a line only report / return pictures for the model (C-AI-001 30): no "preview or direct" question for them."""
    if tool == "symmetrize":
        return not args.get("check_only")
    if tool == "cut_keep":
        return bool(args.get("planes") or args.get("line"))
    return True


def tidy(tool, ai):
    """The model's part of a result, with what the core says there that does not fit the call: the core answers a
    symmetrize check (check_only) with the same "pictures" stage as cut_keep's grid pictures, and its next step about
    marking a cut line on pictures (core 8bdcd5d): a check gets its own next step instead."""
    if tool == "symmetrize" and isinstance(ai, dict) and ai.get("ok") and ai.get("stage") == "pictures":
        ai = dict(ai, stage="checked",
                  next="Only a check: nothing was changed. Tell the user the mirror plane and how well the two sides match in "
                       "plain words; call symmetrize again without check_only only when the user wants it made symmetric.")
        if not ai.get("pictures"):
            ai.pop("pictures", None)
    return ai


# actions that replace a part's mesh and write its paint: the app records two steps, so Ctrl+Z is pressed twice (the
# card's undo button and undo_step undo both at once; C-AI-001 30.4)
TWO_STEP_UNDO = ("symmetrize", "cut_keep")


def needs_confirmation(tool):
    return TOOLS.get(tool, (None, True))[1]


# the choices of the "choice" flow's card (D-PLG-006 27): follow the photo's colours, or combine the printer's filaments
WAYS = ("photo", "printer")

# the "remove" flow's card (D-PLG-006 29): delete the parts an assembly left over (the default) or keep them
REMOVE = ("delete", "keep")


def flow(tool):
    """"preview" when the card asks "preview first or finish directly", "refine" (always a preview), "choice" (the
    colouring question's buttons), "remove" (delete or keep the parts an assembly left over), else None."""
    spec = TOOLS.get(tool)
    return spec[4] if spec else None


def core_command(tool):
    return TOOLS[tool][0]


class Core:
    """The assistant core in service mode (`slicer-ai --stdio`): one command at a time; progress notices go to
    on_progress(fraction, stage)."""

    def __init__(self, exe, env, creationflags=0, log=None):
        self._log = log or (lambda text: None)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._pending = {}
        self.on_progress = None
        self.proc = subprocess.Popen([exe, "--stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                     creationflags=creationflags, start_new_session=os.name != "nt")
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        for line in self.proc.stderr:
            self._log("core: " + line.decode("utf-8", "replace").rstrip()[:300])

    def _read(self):
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("method") == "progress" and self.on_progress:
                p = msg.get("params") or {}
                self.on_progress(p.get("fraction"), p.get("stage"))
                continue
            with self._lock:
                slot = self._pending.pop(msg.get("id"), None)
            if slot is not None:
                slot["msg"] = msg
                slot["event"].set()
        with self._lock:
            for slot in self._pending.values():
                slot["msg"] = {"error": {"message": "the core stopped"}}
                slot["event"].set()
            self._pending.clear()

    def call(self, method, params, timeout=900):
        rid = next(self._ids)
        slot = {"event": threading.Event()}
        with self._lock:
            self._pending[rid] = slot
        try:
            self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except OSError as ex:
            return {"ok": False, "error": {"code": "core_stopped", "message": str(ex)}}
        if not slot["event"].wait(timeout):
            return {"ok": False, "error": {"code": "timeout", "message": "the core did not answer"}}
        msg = slot["msg"]
        if "error" in msg:
            return {"ok": False, "error": {"code": "core_error", "message": (msg["error"] or {}).get("message", "")}}
        return msg.get("result")

    def run(self, command, args, data_dir, session, work_dir):
        return self.call("run", {"command": command, "args": args, "data_dir": data_dir, "session": session, "work_dir": work_dir})

    def tool(self, action, args, data_dir, session, work_dir, lang=None):
        """The core's tool for an action: {"ai": what the model gets, "ui": what the card shows}. A core without that
        tool (older than this shell) gets outdated(action) instead of its bare "unknown tool" error."""
        params = {"name": CORE_TOOL[action], "arguments": args, "data_dir": data_dir, "session": session, "work_dir": work_dir}
        if lang:
            params["lang"] = lang
        known = self.tools()
        if known is not None and CORE_TOOL[action] not in known and CORE_TOOL[action] not in HELLO_UNLISTED:
            return outdated(action)
        result = self.call("tools/call", params)
        error = result.get("error") if isinstance(result, dict) and result.get("ok") is False else None
        if isinstance(error, dict) and str(error.get("message", "")).startswith("unknown tool"):
            return outdated(action)
        return result

    def tools(self):
        """The tool names the core lists in its hello answer (asked once), None when it does not say."""
        if not hasattr(self, "_tools"):
            answer = self.call("hello", {}, timeout=60)
            names = answer.get("tools") if isinstance(answer, dict) and answer.get("ok") is not False else None
            self._tools = set(names) if isinstance(names, list) else None
            self._log("core hello: %s" % (sorted(self._tools) if self._tools is not None else answer))
        return self._tools

    def stop(self):
        try:
            self.call("shutdown", {}, timeout=10)
        except Exception:
            pass
        try:
            self.proc.stdin.close()
            self.proc.wait(5)
        except Exception:
            self.proc.kill()


def split(result):
    """(for the model, for the card). A failure before the core answered is the same for both."""
    if isinstance(result, dict) and "ai" in result and "ui" in result:
        return result["ai"] or {}, result["ui"] or {}
    result = result if isinstance(result, dict) else {"ok": False, "error": {"message": "no answer"}}
    return result, result


MAX_PICTURE_BYTES = 20 * 1024 * 1024


def tool_result(result):
    """The tool's answer to Codex: the core's envelope as text; its "pictures" (paths, e.g. find_regions' numbered views)
    follow as images for the model to look at."""
    ok = bool(isinstance(result, dict) and result.get("ok"))
    pictures = []
    if isinstance(result, dict) and result.get("pictures"):
        result = dict(result)
        pictures = result.pop("pictures") or []
    items = [{"type": "inputText", "text": json.dumps(result, ensure_ascii=False)}]
    for path in pictures:
        if isinstance(path, str) and os.path.isfile(path) and os.path.getsize(path) <= MAX_PICTURE_BYTES:
            mime = "image/jpeg" if os.path.splitext(path)[1].lower() in (".jpg", ".jpeg") else "image/png"
            with open(path, "rb") as f:
                items.append({"type": "inputImage", "imageUrl": "data:%s;base64,%s" % (mime, base64.b64encode(f.read()).decode())})
    return {"contentItems": items, "success": ok}


def shown_args(args):
    """The arguments as the card lists them: a paint list as "8, 9 → 2" lines."""
    out = {k: v for k, v in args.items() if k != "image"}
    if isinstance(out.get("paint"), list):
        out["paint"] = [", ".join(str(r) for r in e.get("regions") or []) + " → " +
                        ("📷" if e.get("from_picture") else str(e.get("filament") or e.get("colour") or ""))
                        for e in out["paint"] if isinstance(e, dict)]
    if isinstance(out.get("changes"), list):
        out["changes"] = [str(e.get("filament")) + " → " + str(e.get("colour")) for e in out["changes"] if isinstance(e, dict)]
    if isinstance(out.get("plan"), dict):
        # one line per group: "tank (stack): #41, #42, #31"
        out["plan"] = [str(gr.get("name")) + " (" + str(gr.get("kind") or "stack") + "): " +
                       ", ".join("#" + str(p.get("object")) for p in gr.get("parts") or [] if isinstance(p, dict)) +
                       (" | " + str(gr.get("beside")) + " " + str(gr.get("angle", 0)) + "°" if gr.get("beside") else "")
                       for gr in out["plan"].get("groups") or [] if isinstance(gr, dict)]
    if isinstance(out.get("objects"), list):
        out["objects"] = ["#" + str(o) for o in out["objects"]]
    if isinstance(out.get("planes"), list):
        # one line per cut: "(x, y, z) → (a, b, c)", the normal pointing at the part to keep
        out["planes"] = ["(" + ", ".join(_num(v) for v in p.get("point") or []) + ") → (" +
                         ", ".join(_num(v) for v in p.get("normal") or []) + ")" for p in out["planes"] if isinstance(p, dict)]
    if isinstance(out.get("line"), dict):
        ln = out["line"]
        out["line"] = (str(ln.get("view") or "") + ": " + " – ".join("(" + ", ".join(_num(v) for v in pt) + ")"
                                                                   for pt in ln.get("points") or [] if isinstance(pt, list)) +
                       " | ✓ (" + ", ".join(_num(v) for v in ln.get("keep_point") or []) + ")")
    if isinstance(out.get("from_printer"), list):
        out["from_printer"] = [str(n) for n in out["from_printer"]]
    return out


def _num(v):
    """A number as the card lists it (no trailing .0)."""
    return ("%g" % v) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)


def declined(reason):
    return {"contentItems": [{"type": "inputText", "text": json.dumps({"ok": False, "declined": True, "summary": reason}, ensure_ascii=False)}],
            "success": False}
