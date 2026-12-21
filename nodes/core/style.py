"""
File    : style.py
Purpose : Defines the `Style` and `StyleSet` classes and the helpers used to
          parse, store and apply visual styles to text prompts.
Author  : Martin Rizzo | <martinrizzo@gmail.com>
Date    : Apr 30, 2026
Repo    : https://github.com/martin-rizzo/ComfyUI-ZImagePowerNodes
License : MIT
- - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
                          ComfyUI-ZImagePowerNodes
         ComfyUI nodes designed specifically for the "Z-Image" model.
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

 [PUBLIC API]

    Style:
        A class representing a single visual style.
        Exposes these properties:
         - `.name`, `.slug`, `.category`, `.description`, `.tags`, `.version`, `.version_tuple`
        as well as these useful methods:
         - `.apply_to_prompt(...)`      renders the style template against a user prompt.

    StyleSet:
        A class representing a collection of visual styles.
        Stores multiple `Style` objects indexed by their names, and exposes
        the property `.sorted_list`, as well as these useful methods:
         - `StyleSet.from_string()`    creates a new `StyleSet` from a multi-line raw string.
         - `.add_styles_from_string()` adds style definitions from a multi-line raw string.
         - `.add_style()`              adds a single `Style` object to the set.
         - `.get()`                    retrieves a style by name.
         - `.by_category()`            makes a new `StyleSet` instance filtered by category.
         - `.by_version()`             makes a new `StyleSet` instance filtered by version.
         - `.categories()`             lists the style categories stored in the set.
         - `.names()`                  lists the style names stored in the set.
         - `.quoted_names()`           lists the quoted style names stored in the set.
         - `.canonical_names()`        lists the canonical style names stored in the set.
        It also supports the usual container protocol:
         - `len()`, `in`, `[]`, `del`, iteration and copying.

    remove_style_from_text(text, name)
        Deletes a ">>>" style block from a raw style-definition string.

    append_style_to_text(text, name, template)
        Appends a new ">>>" style block at the end of a raw style-definition string.

"""
from __future__ import annotations
import re
import unicodedata
from   typing          import Iterator
from   collections.abc import KeysView
from   .system         import logger
from   .palette        import Palette
VersionTuple = tuple[int, int, int]
CommandTuple = tuple[str,str,str,str]

# Pattern used to remove non-alphanumeric characters.
_CLEAN_PATTERN = re.compile(r"[^a-z0-9_]")

# Pattern used to extract the command name from a string.
# (it also accepts the bracketed cheat-code form, e.g. "[@@]")
_COMMAND_NAME_PATTERN = re.compile(r'[a-zA-Z0-9.@*#+\[\]-]+')

# Pattern used to extract 'cheat-codes' from template or prompts.
_CHEATCODE_PATTERN_LEGACY = re.compile(r"\*\*([@*#+-]+)")
_CHEATCODE_PATTERN        = re.compile(r"\[([@*#+-]+)\][ \t]*")

# For undefined order, we use a tuple with two very high values.
_UNDEFINED_ORDER = (999_999, 999_999)

# List of style names that should be treated as empty/null styles.
_INVALID_STYLE_NAMES = ( "", "none", "undefined" )

# Tags used to delimit the slices.
# Each one must be placed on its own line, with nothing else on it.
SLICE_MODE_BEGIN  = "{-----"  #< Marks the beginning of the slicing mode
SLICE_MODE_END    = "-----}"  #< Marks the end of the slicing mode
NEXT_SLICE_MARKER = "------"  #< Indicates the start of the next slice

# Maximum number of effective characters allowed for a prompt to be considered "short"
# (used by `Style.is_short_prompt`)
_SHORT_PROMPT_MAX_CHARS = 160

# Weight assigned to East-Asian glyphs when measuring the effective prompt length
# (used by `Style.is_short_prompt`)
_CJK_CHAR_WEIGHT = 3

#=============================== Style CLASS ===============================#

class Style:
    """
    Represents a visual style with its name, template, description, and tags.

    Attributes:
        name        : The name of the style.
        template    : A string with the template to be injected into the prompt.
        description : A string with the description for the style.
        tags        : A string containing tags associated with the style.
        category    : A string with the category name to which this style belongs.
        version     : A string indicating the version to which this style belongs, e.g. "2.1.0"
        order       : An optional tuple used to determine the order of the styles;
                      this attribute is used internally by the `StyleSet` class
                      when sorting the styles and should not be set by the user.

    Properties:
        version_tuple : Returns the version as a tuple of three integers.
        quoted_name   : A string containing the style's name but surrounded by double quotes.
        slug          : A string with the slug version of the style's name for URL use.

    Example:
        >>> style = Style( "cinematic",
        ...     template    = "{$@}, rendered in epic cinematic lighting",
        ...     description = "Ultra-realistic blockbuster look",
        ...     tags        = "photoreal, movie, 8k",
        ...     category    = "photo",
        ...     version     = "1.0.0"
        ... )
        >>> style.quoted_name
        '"cinematic"'
    """
    def __init__(self,
                 name       : str,
                 *,
                 template   : str | list[str],
                 description: str                        = "",
                 tags       : str                        = "",
                 category   : str                        = "",
                 version    : str | VersionTuple         = (0, 0, 0),
                 order      : tuple[int, int]            = _UNDEFINED_ORDER,
                 ):
        self.name          : str                      = name.strip()
        self.template      : str                      = ""
        self.description   : str                      = description.strip()
        self.tags          : str                      = tags.strip()
        self.category      : str                      = category.strip()
        self.order         : tuple[int, int]          = order
        self._versiontup   : VersionTuple             = (0, 0, 0)
        self._cmds_by_slice: list[list[CommandTuple]] = []

        # convert version to tuple if necessary
        if isinstance(version, str):
            self._versiontup = Style.make_version_tuple(version)
        elif isinstance(version, tuple) and len(version) == 3:
            self._versiontup = version
        else:
            raise ValueError("Invalid version format. Expected a string or a tuple of 3 integers.")

        # ensure `self.template` is always a string with its leading and trailing whitespace stripped
        if isinstance(template, str):
            self.template = template.strip()
        elif isinstance(template, list):
            self.template = "\n".join(template).strip()
        else:
            raise ValueError("Invalid template format. Expected a string or a list of strings.")

        # build a template for each slice within the original template
        # (slices are defined by text segments enclosed in "{-----" ... "-----}" blocks)
        sliced_templates = self._parse_sliced_templates(self.template)
        for sliced_template in sliced_templates:
            # transform the template into easy-to-process commands
            # (one group of commands per slice found)
            commands = self._parse_commands(sliced_template)
            self._cmds_by_slice.append( commands )


    def apply_to_prompt(self,
                        prompt : str, *,
                        palette: Palette | None     = None,
                        slice  : int                = 0,
                        default: str | None         = None,
                        support_legacy_cheats: bool = False
                        ) -> str:
        """
        Applies the style template to a prompt and returns the resulting text.

        Args:
            prompt  : The text prompt to be styled.
                      Its leading and trailing whitespace is stripped, and any
                      cheat-codes found at its beginning are extracted and removed.
            palette : Optional `Palette` used to resolve the color variables of the template.
            slice   : Index of the template slice to use. If the index is out of range,
                      slice 0 is used as a fallback, unless a `default` string is provided.
                      When the template defines no slices, the whole template is considered slice 0.
            default : Optional string returned as-is when `slice` is out of range.
            support_legacy_cheats: If True, the deprecated cheat-code syntax is also
                      recognized: in addition to the bracketed form (`"[++@@] A portrait"`),
                      cheat-codes prefixed by a double asterisk are accepted
                      (`"**++@@ A portrait"`).

        Returns:
            The fully processed and styled prompt,
            or `default` if the requested slice is out of range and `default` was provided.
        """
        result = []

        # extract cheat-codes from the user prompt
        cheatcodes, prompt = self._extract_cheatcodes(prompt.strip(), support_legacy_cheats=support_legacy_cheats)

        # if the requested slice is out of range, the behavior depends on `default`:
        #  - if a `default` string was provided, it is returned as-is;
        #  - otherwise, the slice 0 is used as a fallback.
        #
        # slice 0 is always safe to use: when the template defines no slices,
        # the entire template is treated as slice 0.
        #
        slice_index: int = slice
        if not (0 <= slice_index < len(self._cmds_by_slice)):
            if isinstance(default, str):
                return default
            else:
                slice_index = 0

        # extract the list of commands from the selected slice
        commands: list[CommandTuple] = self._cmds_by_slice[slice_index]

        # process the template commands one by one
        for command_name, command_extra, param1, param2 in commands:

            # STR: literal text copied verbatim from the template.
            if command_name == "STR":
                result.append( param1 )

            # PROMPT: injects the user's prompt, wrapped between parameters from the template.
            elif command_name == "PROMPT" or command_name == "@":
                result.append( param1 + prompt + param2 )

            # IFPAL: inserts a palette-dependent text.
            #   - when a palette is selected, insert param1 with its colors resolved against the palette;
            #   - otherwise, insert the fallback text stored in param2.
            elif command_name == "IFPAL":
                if palette: result.append( palette.resolve_variables( param1 ) )
                else      : result.append( param2 )

            # CHEAT: inserts a cheat-code if the user enabled it in the prompt.
            #   - if the cheat is enabled, insert param1,
            #   - otherwise, insert the fallback text stored in param2.
            elif command_name == "CHEAT":
                cheat = command_extra
                if self._is_cheat_activated(cheat, cheatcodes): result.append( param1 )
                else                                          : result.append( param2 )

        return "".join(result)

    @property
    def version(self) -> str:
        """Returns the version formatted as a semantic version string 'X.Y.Z'."""
        return '.'.join(map(str, self._versiontup))

    @property
    def version_tuple(self) -> VersionTuple:
        """Returns the version as a tuple of three integers."""
        return self._versiontup

    @property
    def quoted_name(self) -> str:
        """A string containing the style's name but surrounded by double quotes."""
        return f'"{self.name}"'


    @property
    def slug(self) -> str:
        """A string with the slug version of the style's name for URL use."""
        return self.canonicalize_name(self.name)


    @staticmethod
    def canonicalize_name(name: str) -> str:
        """
        Normalize the style name.

        The transformation pipeline is:
          1. Return empty string immediately if the name is empty.
          2. Unicode NFD normalization removing diacritics such as accents, tildes, etc.
          3. Lower-case, strip surrounding whitespace.
          4. Replace spaces and hyphens with underscores.
          5. Remove quotation (`'`, `"`)
          6. Guard against null cases (empty string, "-", "none", "null").
          7. Replace any remaining non-alphanumeric character with "x".

        Args:
            name: The style name to canonicalize.

        Returns:
            The canonicalized style name, that contains only lowercase ASCII
            letters, digits, and underscores; suitable for use in URLs, ids, etc;
            or empty string if the input name is invalid or empty.

        Examples:
            >>> Style.canonicalize_name("Cinematic Look")
            'cinematic_look'
            >>> Style.canonicalize_name("8k PHOTO STYLE")
            '8k_photo_style'
            >>> Style.canonicalize_name("Zürich")
            'zurich'
            >>> Style.canonicalize_name("")
            ''
            >>> Style.canonicalize_name("None")
            ''
        """
        # return empty string immediately if the name is empty.
        if not isinstance(name, str) or not name:
            return ""

        # unicode NFD normalization removing diacritics such as accents, tildes, etc.
        name = unicodedata.normalize("NFD", name)
        name = "".join(c for c in name if not unicodedata.combining(c))

        # lower-case, strip surrounding whitespace.
        # replace spaces and hyphens with underscores.
        name = name.lower().strip().replace(" ", "_").replace("-", "_")

        # remove quotation (`'`, `"`)
        name = re.sub(r"['\"`]", "", name)

        # guard against null cases (empty string, "-", "none", "null").
        if name in ("", "-", "none", "null"):
            return ""

        # replace any remaining non-alphanumeric character with "x".
        return _CLEAN_PATTERN.sub("x", name)


    @staticmethod
    def make_version_tuple(version_str: str) -> VersionTuple:
        """
        Parses a version string into a tuple of three integers (major, minor, and patch).

        The version string can be in one of the following formats:
          - Compact format    : 'v20' or '81' which are interpreted as (2, 0, 0) and (8, 1, 0).
          - Traditional format: '2.0.4' or 'v8.1' which are interpreted as (2, 0, 4) and (8, 1, 0).
        The leading 'v' or 'V' character is optional and will be stripped from the string.

        Args:
            version_str (str): The version string to parse.
        Returns:
            VersionTuple: A tuple of three integers (X, Y, Z) representing
                          the major, minor, and patch versions.
                          Returns (0, 0, 0) if parsing fails.
        """
        if not isinstance(version_str, str) or not version_str:
            return (0, 0, 0)

        # remove leading 'v' or 'V' characters
        clean_str = version_str.strip().lstrip('vV')

        if '.' in clean_str:
            # split by '.' and convert to integers if possible
            # '1.2.3' -> ['1', '2', '3']
            digits = [int(p) for p in clean_str.split('.') if p.isdigit()]
        else:
            # for compact format, split into individual digits
            # '123' -> [1, 2, 3] || '92' -> [9, 2]
            digits = [int(char) for char in clean_str if char.isdigit()]

        # ensure there are at least three elements by padding with zeros and return
        digits = digits + [0, 0, 0]
        return (digits[0], digits[1], digits[2])


    @staticmethod
    def is_short_prompt(prompt: str, *,
                        max_chars: int = _SHORT_PROMPT_MAX_CHARS
                        ) -> bool:
        """
        Determines whether a prompt is short enough to be considered "light".

        A prompt is regarded as short when it carries little descriptive
        information, which usually happens when the user types only a few
        words. Callers can use this to decide whether to skip applying the
        style template to prompts that are too short.

        Args:
            prompt   : The text prompt to evaluate.
            max_chars: Maximum number of effective characters allowed for
                       the prompt to be considered short.

        Returns:
            True if the prompt is empty or short, False otherwise.

        Example:
            >>> Style.is_short_prompt("a cat sitting on a wooden chair")
            True
            >>> Style.is_short_prompt("a majestic lion roaring under the golden "
            ...                       "sunlight of the vast african savannah at sunset")
            False
        """
        if not prompt:
                return True

        # fast path: pure ASCII text can never contain CJK characters,
        # so if it already fits within `max_chars` we can return early.
        if prompt.isascii():
            if len(prompt) <= max_chars: return True

            # ASCII mode: count the characters,
            # skipping whitespace and control codes
            chars = 0
            for ch in prompt:
                if ord(ch) <= 32: continue
                chars += 1
                if chars > max_chars:
                    return False

        else:

            # unicode mode: count the characters, assigning a higher weight
            # to East-Asian (CJK) glyphs, which carry more information
            cjk_weight = _CJK_CHAR_WEIGHT
            chars = 0
            for ch in prompt:
                code = ord(ch)
                if code <= 32: continue
                if ( (0x4E00 <= code <= 0x9FFF) or (0xAC00 <= code <= 0xD7AF) or
                     (0x3040 <= code <= 0x30FF) or (0x3400 <= code <= 0x4DBF) or
                     (0xF900 <= code <= 0xFAFF)
                ):    chars += cjk_weight
                else: chars += 1
                if chars > max_chars:
                    return False

        return True


    @staticmethod
    def _extract_command_and_params(input_string: str, pos: int) -> tuple[int, str, str, str, str]:
        """
        Extract a single template command starting at `pos`.

        The expected syntax is `NAME.extra param1|param2}`, where:
          - `NAME`                is the command name, returned in upper case;
          - `.extra`              is an optional suffix attached to the name;
          - `param1` and `param2` are the optional parameters, delimited by '|'
                                  and terminated by '}'.
        Args:
            input_string : The source string being parsed.
            pos          : The index at which the command begins.
        Returns:
            A tuple `(pos, command_name, command_extra, param1, param2)`,
            where `pos` is the index right after the end of the command and
            the remaining items are the parsed fields.
        """
        command = ""
        params  = ["", ""]

        # Use re.finditer or match with pos to avoid slicing the input_string
        match = _COMMAND_NAME_PATTERN.match(input_string, pos=pos)
        if match:
            command = match.group()
            pos     = match.end()

        for idx in range(len(params)):

            # skip whitespaces if any
            while pos < len(input_string) and input_string[pos].isspace():
                pos += 1

            if pos >= len(input_string):
                break

            first_char = input_string[pos]

            # if end-of-command is reached, break the parameter loop
            if first_char == '}':
                pos += 1
                break

            # if end-of-param is reached, the parameter is empty
            elif first_char == '|':
                pos += 1
                continue

            # if the param starts with quotes, extract everything enclosed in quotes
            elif first_char in ('"', "'"):
                quote_char = first_char
                end_pos    = input_string.find(quote_char, pos+1)
                if end_pos == -1:
                    raise ValueError(f"Missing closing quotes: {quote_char}")
                params[idx] = input_string[pos+1:end_pos]
                pos  = end_pos+1

            # if the parameter is not quoted, extract until the first pipe "|" or "}"
            else:
                endparam   = input_string.find('|', pos)
                endcommand = input_string.find('}', pos)
                end_pos = min( endparam if endparam>=0 else 99999, endcommand if endcommand>=0 else 99999 )
                if end_pos == 99999:
                    command_name = command.partition('.')[0].upper() or "<UNKNOWN>"
                    raise ValueError(
                        f"Could not find the end of the parameter for the '{command_name}' command: missing parameter separator '|' or closing '}}'.")
                params[idx] = input_string[pos:end_pos].strip()
                pos = end_pos+1
                if end_pos == endcommand:
                    break

        command_name, _, command_extra = command.partition('.')
        return pos, command_name.upper(), command_extra, params[0], params[1]


    @staticmethod
    def _extract_cheatcodes(prompt: str, /,*, support_legacy_cheats: bool = False) -> tuple[str, str]:
        """
        Extracts the cheat-codes from the beginning of a user prompt.

        Cheat-codes are optional markers placed at the very beginning of the
        prompt, wrapped in square brackets (`"[...]"`) and made up of one or
        more of the characters `@`, `*`, `#`, `+` and `-`, grouped in pairs
        (e.g. `"[++@@] A portrait of a woman"`).

        Args:
            prompt: The raw user prompt, which may or may not begin with cheat-codes.
            support_legacy_cheats: If True, the deprecated cheat-code syntax is also
                    recognized: in addition to the bracketed form (`"[++@@] A portrait"`),
                    cheat-codes prefixed by a double asterisk are accepted
                    (`"**++@@ A portrait of a woman"`).

        Returns:
            A tuple of `(cheat_codes, remaining_prompt)` where:
            - `cheat_codes`: the characters found inside the brackets (e.g. `"++@@"`),
                             or an empty string if no cheat-code was found.
            - `remaining_prompt`: the prompt with the cheat-codes removed.

        Example:
            >>> Style._extract_cheatcodes("[++@@] A portrait of a woman")
            ('++@@', 'A portrait of a woman')
        """
        # default bracketed syntax is always supported,
        # the legacy syntax is supported on top of it only when requested
        match = _CHEATCODE_PATTERN.match(prompt)
        if not match and support_legacy_cheats:
            match = _CHEATCODE_PATTERN_LEGACY.match(prompt)

        if match:
            return match.group(1), prompt[match.end():].lstrip()
        return "", prompt


    @staticmethod
    def _is_cheat_activated(cheat: str, cheatcodes: str) -> bool:
        """Return True if `cheat` appears at an even (pair-aligned) position."""
        idx: int = cheatcodes.find(cheat) if len(cheat) == 2 else -1
        while idx != -1:
            if idx % 2 == 0:
                return True
            idx = cheatcodes.find(cheat, idx + 1)
        return False 


    @staticmethod
    def _parse_sliced_templates(template: str | list[str]) -> list[list[str]]:
        """
        Splits a style template into one or more independent slices of text lines.

        A template may hold several alternative versions of the same text
        ("slices"), delimited by the following markers:

            "{-----"  -> begins the slicing mode.
            "------"  -> closes the current slice and opens the next one.
            "-----}"  -> ends the slicing mode.

        Lines found outside of any slice block are considered *shared*: they are
        copied into every slice, which makes them ideal for common text such as
        the final prompt injection. Lines found inside a slice belong only to
        that slice.

        Args:
            template: The raw template, either as a single string or as a list
                      of text lines.

        Returns:
            A list of slices, where each slice is a list of text lines.
            The result always contains at least one slice: if the template has
            no slicing markers, the whole template is returned as a single slice.

        Example:
            >>> Style._parse_sliced_templates("shared\n{-----\nA\n------\nB\n-----}")
            [['shared', 'A'], ['shared', 'B']]
        """

        # ensure `template_lines` is always a list where each element is one text line of the template
        template_lines: list[str]
        if   isinstance(template, str ): template_lines = template.splitlines()
        elif isinstance(template, list): template_lines = template
        else: raise ValueError("Invalid template format. Expected a string or a list of strings.")

        # lines found outside any slice block; they are shared by every slice
        shared_lines : list[str]       = []
        slices       : list[list[str]] = []
        slice_index  : int             = -1

        # walk through the template line by line,
        # handling markers and regular text lines
        for line in template_lines:

            # slice-mode begin marker -> start slicing with slice_index = 0
            if line == SLICE_MODE_BEGIN and slice_index == -1:
                slice_index = 0
                continue

            # next-slice marker -> advance to the following slice (slice_index + 1)
            if line == NEXT_SLICE_MARKER and slice_index >= 0:
                slice_index += 1
                continue

            # slice-mode end marker -> leave slicing by setting slice_index = -1
            if line == SLICE_MODE_END and slice_index >= 0:
                slice_index = -1
                continue

            # 'line' is a regular text line, so we must decide where to store it:
            #  - if we are not inside any slice (slice_index == -1),
            #    append the line to every existing slice as well as to `shared_lines`
            if slice_index == -1:
                shared_lines.append(line)
                for current_slice in slices:
                    current_slice.append(line)
                continue

            # at this point we are inside the slice selected by `slice_index`,
            # so the line is appended only to that slice; but....
            # if `slices[slice_index]` does not exist yet, create it as a
            # line-by-line copy of the text lines stored in `shared_lines`
            while len(slices) <= slice_index:
                slices.append( list(shared_lines) )

            # now `slices[slice_index]` exists, so append the line to it
            slices[slice_index].append(line)


        return slices if slices else [ shared_lines ]



    @staticmethod
    def _parse_commands(template: str | list[str]) -> list[CommandTuple]:
        """
        Parses a style template into a flat list of commands and text segments.

        A template is plain text that may embed commands wrapped in `{$ ... }`
        blocks. Each command follows this syntax:

            {$NAME.extra param1|param2}

        where `NAME` is the command name (optionally followed by a `.extra`
        suffix), and `param1` / `param2` are its parameters separated by a pipe
        character. A parameter may be enclosed in quotes (`"` or `'`), in which
        case everything between the quotes is taken verbatim.

        The following command names are recognized:

            "PROMPT"  : injects the user prompt between `param1` and `param2`.
            "IFPAL"   : inserts `param1` when a palette is selected,
                        otherwise inserts the fallback text `param2`.
            "CHEAT.xx": inserts `param1` when the cheat-code `xx` was enabled
                        in the user prompt, otherwise inserts the fallback text `param2`.
                        `xx` must be exactly 2 characters long, and each one of them
                        must be one of: '@', '*', '#', '+' or '-'.

        Abbreviations:
            "@"      : abbreviation of "PROMPT"; injects the user prompt, e.g. "{$@}"
            "[xx]"   : abbreviation of "CHEAT"; e.g. "{$[++] param1 | param2}"
            "**xx"   : abbreviation of "CHEAT" (deprecated); e.g. "{$**++ param1 | param2}"

        Any other command name is considered invalid: it is reported through
        the logger and kept as plain text.

        Args:
            template: The raw template, either as a single string or as a list of text lines.

        Returns:
            A list of `CommandTuple` items, each one being a
            `(command_name, command_extra, param1, param2)` tuple.

        Example:
            >>> Style._parse_commands("A {$@} of {$IFPAL red|blue} cat")
            [('STR'   , '', 'A '  , ''    ),
             ('PROMPT', '', ''    , ''    ),
             ('STR'   , '', ' of ', ''    ),
             ('IFPAL' , '', 'red' , 'blue'),
             ('STR'   , '', ' cat', ''    )]
        """

        # ensure `input_text` is always a string holding the full template content
        input_text: str
        if   isinstance(template, str ): input_text = template
        elif isinstance(template, list): input_text = "\n".join(template)
        else: raise ValueError("Invalid template format. Expected a string or a list of strings.")

        pos = 0
        commands: list[CommandTuple] = []
        while True:

            # find the next command, break the loop if no command found
            command_pos = input_text.find("{$", pos)
            if command_pos<0:
                break

            # command found!
            # add as simple "STRING" everything that's there until the beginning of the command
            if command_pos>pos:
                commands.append(( "STR", "", input_text[pos:command_pos], "" ))
                pos = command_pos

            # extract the whole information of the command,
            end_pos, command_name, command_extra, param1, param2 = Style._extract_command_and_params(input_text, pos+2)
            discard_cmd = False

            # convert abbreviated forms into valid commands
            if command_name == "@":
                command_name, command_extra  = "PROMPT", ""
            elif command_name.startswith("**"):
                command_name, command_extra = "CHEAT", command_name[2:]
            elif command_name.startswith("[") and command_name.endswith("]"):
                command_name, command_extra = "CHEAT", command_name[1:-1]
                if len(command_extra) != 2:
                    logger.warning(f"Invalid cheat-code '{command_extra}' in style template, " "the {$[xx]} abbreviation requires exactly 2 characters")
                    discard_cmd = True

            # if the command still cannot be recognized, report the problem and discard it
            if not command_name in ( "STR", "PROMPT", "IFPAL", "CHEAT" ):
                logger.debug(f"Invalid command '{command_name}' in style template")
                discard_cmd = True

            # if the command was discarded because of an error,
            # keep the raw text as a simple "STR" (literal string) instead
            if discard_cmd:
                commands.append(( "STR", "", input_text[pos:end_pos], "" ))
                pos = end_pos
                continue

            # if everything went well and no error was found,
            # add the parsed command and advance past it
            commands.append(( command_name, command_extra, param1, param2 ))
            pos = end_pos


        # add any remaining text as a simple "STRING"
        if pos<len(input_text):
            commands.append(( "STR", "", input_text[pos:], "" ))

        return commands


    def __repr__(self) -> str:
        """Return an unambiguous string representation of the Style instance that can be used to recreate it."""
        return (
            f"{type(self).__name__}({self.name!r}, "
            f"template={self.template!r}, "
            f"description={self.description!r}, "
            f"tags={self.tags!r}, "
            f"category={self.category!r}, "
            f"version={self.version!r}, "
            f"order={self.order!r})"
        )


#============================= StyleSet CLASS ==============================#

class StyleSet:
    """
    A class representing a set of visual styles.
    """

    # Order for categories, lower values come first.
    # (unlisted categories will be placed after these, order = 999)
    CATEGORY_SORT_ORDER = {
        "photo"       : 0,
        "illustration": 1,
        "wild"        : 2
    }

    def __init__(self,
                 styles: StyleSet | None = None,
                 ) -> None:
        """
        Initialize the StyleSet with an optional `StyleSet` instance to copy from.

        The styles are stored internally in a dictionary indexed by their
        canonical names, so the given instance is shallow-copied: the new set
        holds references to the same `Style` objects.

        Args:
            styles: An optional `StyleSet` instance to copy from,
                    or None to start with an empty set.
        """
        self._styles_by_canonical: dict[str, Style]   = {}
        self._sorted_list        : list[Style] | None = None
        self._sequence_index     : int                = 0

        if styles is None:
            pass

        elif isinstance(styles, StyleSet):
            # copy the internal dictionary directly (it always is canonicalized)
            self._styles_by_canonical = dict(styles._styles_by_canonical)
            self._sorted_list         = list(styles._sorted_list) if styles._sorted_list is not None else None

        else:
            raise TypeError("Invalid type for styles argument.")


    @property
    def sorted_list(self) -> list[Style]:
        """
        Returns a list of styles sorted by their order property.
        """
        if  self._sorted_list is None:
            self._sorted_list = sorted(
                self._styles_by_canonical.values(),
                key = lambda style: style.order
                )
        return self._sorted_list


    @classmethod
    def from_string(cls,
                    string  : str | list[str],
                    category: str                = "",
                    version : str | VersionTuple = (0,0,0),
                    ) -> StyleSet:
        """
        Create a new StyleSet instance from a multi-line string containing style definitions.

        Args:
           string: A multi-line string containing style definitions.
        Returns:
           A new `StyleSet` instance with styles loaded from the provided string.
        """
        style_set = cls()
        style_set.add_styles_from_string(string, category=category, version=version)
        return style_set


    def add_styles_from_string(self,
                               string : str | list[str],
                               /,*,
                               category: str                = "",
                               version : str | VersionTuple = (0,0,0),
                               ) -> int:
        """
        Parses style definitions from a multi-line string and adds them into the style set.

        This method scans the input string for special marker prefixes that
        delimit style definitions.

        Marker Reference:
            ">>>" - Style definition marker.
                    Indicates the start of a new style. Everything that follows
                    (lines, blank lines, etc.) belongs to this style's definition
                    until another style marker is encountered.
                    The text immediately after ">>>" becomes the style name.
                    Example: ">>>Minimalist Dark" -> creates a style named "Minimalist Dark"
            ">##" - Comment/Metadata marker.
                    All lines that start with ">##" are treated as comments unless
                    they contain a metadata definition (e.g., @DESCRIPTION).
            "@"   - File identifier (must be the first line of the input string).
                    The identifier line is ignored during parsing.
                    Example: "@STYLES"

        Automatic Fallback Behavior:
            If the input string contains NO ">>>" markers, the entire string is
            treated as a single style called "Custom 1".

        Args:
            string   : The input string (or list of lines) containing style definitions.
            category : The default category to assign to styles if not specified.
            version  : Default version assigned to styles that do not specify one.

        Returns:
            The total number of styles that were successfully parsed and added
            to the style set. Returns 0 if the string was empty or contained
            no valid style definitions.

        Example:
            >>> input_string = '''
            ... @STYLES
            ...
            ... >>>Phone Photo
            ... Your photographs have android phone cam-quality.
            ... YOUR PHOTO: {$@}
            ...
            ... >>>Selfie
            ... The subject takes a selfie with their limb outstretched.
            ... THE SELFIE: {$@}
            ... '''
            >>> style_set = StyleSet()
            >>> count = style_set.add_styles_from_string(input_string)
            # Adds 2 styles: "Phone Photo" and "Selfie"
        """
        all_lines = string.strip().splitlines() if isinstance(string,str) else string

        # skip file identifier line if present (must be the first line)
        if all_lines and all_lines[0].startswith("@"):
            all_lines.pop(0)

        # if the input string does not contain any explicit style definitions (>>>),
        # it is assumed to be plain text and automatically assigned to a default
        # style "Custom 1".
        if not any(line.startswith(">>>") for line in all_lines):
            all_lines.insert(0, ">>>Custom 1")

        # add sentinel element to force processing of last style
        all_lines.append(">>>EOF")

        load_count      : int                = 0
        pending_marker  : str                = ""
        pending_content : list[str]          = []
        pending_desc    : str                = ""
        pending_tags    : str                = ""
        pending_category: str                = category
        pending_version : str | VersionTuple = version

        for line in all_lines:
            line = line.rstrip()  #< trailing whitespaces are lost at the end of each line

            # if the line is a comment:
            #   - if the comment starts with '@', attempt to extract the metadata parameters
            #   - otherwise, skip the line completely
            if line.startswith(">##"):
                comment = line[3:].strip()
                if comment.startswith("@"):
                    param, sep, value = comment.partition(":")
                    if not sep:
                        logger.warning(f"Malformed metadata line, missing ':' in {line!r}")
                        continue

                    param = param.strip().upper()
                    value = value.strip()
                    if   param == "@DESCRIPTION": pending_desc     = value
                    elif param == "@DESC"       : pending_desc     = value
                    elif param == "@TAGS"       : pending_tags     = value
                    elif param == "@CATEGORY"   : pending_category = value
                    elif param == "@VERSION"    : pending_version  = value

            # when a new style marker is detected,
            # the previous pending style/content must be processed
            elif line.startswith(">>>"):
                if pending_marker:
                    style = Style(pending_marker[3:],
                                  template    = pending_content,
                                  description = pending_desc,
                                  tags        = pending_tags,
                                  category    = pending_category,
                                  version     = pending_version)
                    if self.add_style(style):
                        load_count += 1

                # reset values to default
                pending_marker   = line
                pending_content  = []
                pending_desc     = ""
                pending_tags     = ""
                pending_category = category
                pending_version  = version

            # the line does not contain any marker,
            # it is text that must be added to the pending content
            else:
                pending_content.append(line)

        return load_count


    def add_style(self, style: Style) -> bool:
        """
        Adds a new Style object to the set.

        The style is indexed by its canonical name internally.
        If the canonical name is empty (invalid style name), the style is silently rejected.

        Args:
            style: The `Style` object to be added.
        Returns:
            True if the style was added, False otherwise.
        """
        canonical_name = Style.canonicalize_name(style.name)

        # reject styles with invalid names or with empty templates
        if canonical_name in _INVALID_STYLE_NAMES or not style.template:
            return False

        # retrieve the order assigned to the style category (defaults to 999)
        category_order = self.CATEGORY_SORT_ORDER.get(style.category, 999)

        # style.order is a tuple = (category_order, sequence_index)
        # this ensures that styles are grouped by category first,
        # and then sorted by their addition time
        if style.order == _UNDEFINED_ORDER:
            style.order = (category_order, self._sequence_index)
        self._styles_by_canonical[canonical_name] = style

        # reset sorted list cache and increment the sequence index
        self._sorted_list = None
        self._sequence_index += 1
        return True


    def get(self, style_name: str, default: Style | None = None) -> Style | None:
        """
        Retrieves a style by name, returning a default value if not found.

        This is a safe alternative to indexing with [] that won't raise a
        KeyError when the style name is missing.

        Args:
            style_name: The name of the style to retrieve.
            default   : Optional value to return if the style is not found.
        Returns:
            The `Style` object if found, otherwise the default value of None.

        Example:
            >>> # Get a non-existing style with default (returns default)
            >>> default_style = Style("fallback")
            >>> style_set = StyleSet()
            >>> style = style_set.get("nonexistent", default_style)
            >>> style.name
            'fallback'
            >>>
            >>> # Get a non-existing style without default (returns None)
            >>> result = style_set.get("nonexistent")
            >>> result is None
            True
        """
        # reject invalid names
        canonical_name = Style.canonicalize_name(style_name)
        if canonical_name in _INVALID_STYLE_NAMES:
            return default

        return self._styles_by_canonical.get(canonical_name, default)


    def by_version(self, version: str | VersionTuple) -> StyleSet:
        """
        Returns a StyleSet that contains every style tagged with `version`.

        Args:
            version: A semantic version string such as "1.0.0".
        Returns:
            A `StyleSet` instance holding styles for the given version.
            If no such version exists, an empty `StyleSet` is returned.
        """
        version_tuple = Style.make_version_tuple(version) if isinstance(version, str) else version
        styles = StyleSet()
        for style in self._styles_by_canonical.values():
            if style.version_tuple == version_tuple:
                styles.add_style(style)
        return styles


    def by_category(self, category: str) -> StyleSet:
        """
        Returns a StyleSet that contains every style with the specified category.

        Args:
            category: The category string used to filter styles.
        Returns:
            A `StyleSet` instance holding styles for the given category.
            If no such category exists, an empty `StyleSet` is returned.
        """
        styles = StyleSet()
        for style in self._styles_by_canonical.values():
            if style.category == category:
                styles.add_style(style)
        return styles


    def names(self) -> list[str]:
        """
        Return a list of all style names stored in the set.

        Returns:
            A list of style names sorted by the style order attribute.

        Example:
            >>> for name in style_set.names():
            ...     print(name)
        """
        return [style.name for style in self.sorted_list]


    def quoted_names(self) -> list[str]:
        """
        Return a list of all quoted style names stored in the set.

        Returns:
            A list of quoted style names sorted by the style order attribute.

        Example:
            >>> for quoted_name in style_set.quoted_names():
            ...     print(quoted_name)
        """
        return [style.quoted_name for style in self.sorted_list]


    def canonical_names(self) -> KeysView[str]:
        """
        Return a dynamic view of all canonical style names stored in the set.

        Canonical names are normalized versions of the style names.
        They are converted to lowercase with:
          - spaces replaced by underscores
          - accent marks removed
          - rare characters converted to 'x'

        Important:
            The returned view is **NOT** sorted by style order attribute.

        Returns:
            A view object containing all canonical style names.

        Example:
            >>> for canonical_name in style_set.canonical_names():
            ...     print(canonical_name)
        """
        return self._styles_by_canonical.keys()


    def categories(self) -> list[str]:
        """
        Returns a list of all categories of the styles stored in the set.
        """
        # get unique categories
        unique_cats = {style.category for style in self._styles_by_canonical.values()}

        # sort using the CATEGORY_SORT_ORDER map,
        # default 999 ensures unlisted categories appear at the end.
        return sorted(
            unique_cats,
            key=lambda c: (self.CATEGORY_SORT_ORDER.get(c, 999), c)
        )


    def __getitem__(self, style_name: str) -> Style:
        """
        Enables access to a specific style by its name.

        The input name is canonicalized before lookup.
        Example usage: `style_set["cinematic_look"]`
        """
        canonical_name = Style.canonicalize_name(style_name)
        return self._styles_by_canonical[canonical_name]


    def __delitem__(self, style_name: str) -> None:
        """
        Removes a style from the set by its name.

        The input name is canonicalized before deletion.
        Example usage: `del style_set["cinematic_look"]`
        """
        canonical_name = Style.canonicalize_name(style_name)
        del self._styles_by_canonical[canonical_name]

        # reset the sorted list cache,
        # otherwise it would still hold the removed style
        self._sorted_list = None


    def __contains__(self, style_name: str) -> bool:
        """
        Checks if a specific style exists in the set.

        The input name is canonicalized before checking.
        Example usage: `"oil_painting" in style_set`
        """
        canonical_name = Style.canonicalize_name(style_name)
        return canonical_name in self._styles_by_canonical


    def __len__(self) -> int:
        """
        Returns the number of styles currently stored in the set.

        Example usage: `len(style_set)`
        """
        return len(self._styles_by_canonical)


    def __iter__(self) -> Iterator[Style]:
        """
        Allows iteration over the Style objects within this set.

        Example usage: `for style in style_set:`
        """
        return iter(self.sorted_list)


    def __repr__(self) -> str:
        """
        Provides a string representation of the StyleSet instance.
        """
        return f"StyleSet(styles={list(self._styles_by_canonical.keys())})"


#================================= HELPERS =================================#

def remove_style_from_text(text: str, name: str) -> str:
    """
    Removes a style definition from the given text.

    Args:
        text: The original text containing multiple style definitions.
        name: The name of the style to be removed.

    Returns:
        The modified text with the specified style removed.
    """
    name_to_find = Style.canonicalize_name(name)
    if not name_to_find:
        return text

    lines = text.splitlines()

    # find the beginning of the style definition
    start = None
    for i, line in enumerate(lines):
        if line.startswith(">>>") and Style.canonicalize_name(line[3:]) == name_to_find:
            start = i
            break
    else:
        return text #<< loop finished without break: name not found

    # find the end of the style definition
    end = None
    for i, line in enumerate(lines[start + 1:], start=start + 1):
        # NOTE: the ">::" and "{#" markers are only kept for compatibility
        # with an older style format, and could be removed
        if line.startswith((">>>", ">::", "{#")):
            end = i
            break

    # remove the style block (inclusive start, exclusive end)
    kept_lines = lines[:start] if end is None else lines[:start] + lines[end:]
    return "\n".join(kept_lines)


def append_style_to_text(text: str, name: str, template: str) -> str:
    """
    Appends a style definition to the given text.
    Args:
        text    : The original text to which the style will be added.
        name    : The name of the new style.
        template: The content defining the new style.
    Returns:
        The modified text with the new style appended.
    """
    return f"{text}>>>{name}\n{template}\n\n\n"



