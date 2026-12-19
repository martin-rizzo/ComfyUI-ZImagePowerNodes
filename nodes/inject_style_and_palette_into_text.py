"""
File    : inject_style_and_palette_into_text.py
Purpose : Injecting a visual style and color palette into a base text prompt.
Author  : Martin Rizzo | <martinrizzo@gmail.com>
Date    : Dec 14, 2026
Repo    : https://github.com/martin-rizzo/ComfyUI-ZImagePowerNodes
License : MIT
- - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
                          ComfyUI-ZImagePowerNodes
         ComfyUI nodes designed specifically for the "Z-Image" model.
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

 ComfyUI V3 Schema official documentation:
 - https://docs.comfy.org/custom-nodes/v3_migration

"""
from enum              import IntEnum
from typing            import Final
from comfy_api.latest  import io
from .core.style       import Style, StyleSet
from .core.palette     import Palette, PaletteSet
from .                 import widgets as zi

class _Slice(IntEnum):
    """Identifies the slices (sections) into which a style template can be divided."""

    MAIN = 0
    """Clearly determines the final image's aesthetic."""

    LAYOUT = 1
    """Subtly modifies the composition and structure of the image."""

    POLISH = 2
    """Typically has a minor impact but refines the fine details."""

# Mapping from generation stage to the corresponding slice index.
# First element is an unused sentinel, since there is no stage 0.
_SLICE_FOR_STAGE: Final[tuple[int, ...]] = (
    0,              # sentinel (no stage 0 exists)
    _Slice.LAYOUT,  # stage1 -> layout
    _Slice.MAIN,    # stage2 -> main
    _Slice.POLISH,  # stage3 -> polish
)



class InjectStyleAndPaletteIntoText(io.ComfyNode):
    xTITLE         = "Inject Style/Palette into Text"
    xDESCRIPTION   = (
        "Injects a visual style and a color palette into your base text to "
        "build a rich, ready-to-use prompt.\n\n"
        "Returns the final prompt together with its stage 1 and stage 3 "
        "variants, plus some other useful information about what was applied. "
        )
    xCATEGORY      = ""
    xCOMFY_NODE_ID = ""
    xDEPRECATED    = False

    #__ INPUT / OUTPUT ____________________________________
    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            display_name  = cls.xTITLE,
            description   = cls.xDESCRIPTION,
            category      = cls.xCATEGORY,
            node_id       = cls.xCOMFY_NODE_ID,
            is_deprecated = cls.xDEPRECATED,
            inputs=[
                io.String.Input ("user_styles",
                                 optional=True, multiline=True, force_input=True,
                                 tooltip="An optional multi-line string defining custom styles. Each style "
                                         "starts with a line containing '>>>' + the style name, followed by "
                                         "the style template on the next lines. The template must include the "
                                         "placeholder '{$@}', which is replaced by the user prompt text.",
                                ),
                io.String.Input ("user_palettes",
                                 optional=True, multiline=True, force_input=True,
                                 tooltip="An optional multi-line string defining custom palettes. Each palette "
                                         "starts with a line containing '>>>' + the palette name, followed by "
                                         "one line per color. Colors must be listed from the brightest to the "
                                         "darkest.",
                                ),
                zi.Style.Input  ("style",
                                 user_input="user_styles", style_marker=">>>", include_none=True,
                                 tooltip="The visual style to be injected to the prompt. "
                                ),
                zi.Palette.Input("palette",
                                 user_input="user_palettes", palette_marker=">>>", include_none=True,
                                 tooltip="The color palette to be injected to the prompt. "
                                ),
                io.Boolean.Input("respect_short_prompts",
                                 tooltip="When enabled, short prompts are treated without applying the full "
                                         "style intensity. This keeps short prompts from being cluttered with "
                                         "details the user never asked for. Disable it to always apply the full style.",
                                ),
                io.String.Input ("prompt",
                                 multiline=True, dynamic_prompts=True,
                                 tooltip="The base text describing the image to generate. It is enriched with "
                                         "the selected style and palette to build the final text that is sent "
                                         "to the model. "
                                ),
            ],
            outputs=[
                io.String.Output("STRING"         , tooltip="The final text with the selected style and palette applied to the prompt."),
                io.String.Output("str_for_stage1" , tooltip="Text variant to use in stage 1. If the style defines per-stage slices, this is the stage 1 version; otherwise it is identical to STRING."),
                io.String.Output("str_for_stage3" , tooltip="Text variant to use in stage 3. If the style defines per-stage slices, this is the stage 3 version; otherwise it is identical to STRING."),
                io.String.Output("style_name"     , tooltip="Name of the visual style applied to the prompt (empty if no style was selected)."),
                io.String.Output("palette_name"   , tooltip="Name of the color palette applied to the prompt (empty if no palette was selected)."),
                io.String.Output("original_prompt", tooltip="The text prompt exactly as it was received, before any style or palette injection."),
            ]
        )

    #__ FUNCTION __________________________________________
    @classmethod
    def execute(cls,
                prompt               : str,
                style                : str | Style      | None = None,
                palette              : str | Palette    | None = None,
                user_styles          : str | StyleSet   | None = None,
                user_palettes        : str | PaletteSet | None = None,
                respect_short_prompts: bool                    = True,
                ) -> io.NodeOutput:
        original_prompt = prompt
        styled_prompt   = prompt
        str_for_stage1  = prompt
        str_for_stage3  = prompt

        # if style is a name (instead of a Style object),
        # resolve it from the provided user styles
        if isinstance(style, str):
            user_style_set: StyleSet
            match user_styles:
                case StyleSet(): user_style_set = user_styles
                case str():      user_style_set = StyleSet.from_string(user_styles)
                case _:          user_style_set = StyleSet()
            style = user_style_set.get(style)

        # if palette is a name (instead of a Palette object),
        # resolve it from the provided user palettes
        if isinstance(palette, str):
            user_palette_set: PaletteSet
            match user_palettes:
                case PaletteSet(): user_palette_set = user_palettes
                case str():        user_palette_set = PaletteSet.from_string(user_palettes)
                case _:            user_palette_set = PaletteSet()
            palette = user_palette_set.get(palette)

        # apply the style template to the original prompt text
        #  - the template may define several slices, one per generation stage,
        #    so each stage gets its own version of the prompt
        #  - if the template does not define a slice for a given stage,
        #    the slice 0 result is used as the default for that stage
        #  - note that slice 0 is always available: if the template does not
        #    define any slice, the whole template is used as slice 0
        if isinstance(style, Style):

            styled_prompt  = style.apply_to_prompt(original_prompt, palette=palette)
            str_for_stage3 = style.apply_to_prompt(original_prompt, palette=palette, slice=_SLICE_FOR_STAGE[3], default=styled_prompt)

            # stage 1 needs special care:
            #  - when the user prompt is very short it carries little weight compared
            #    to the style text. As a result, the image ends up cluttered with
            #    details the user never asked for.
            #  - to avoid that, the 'respect_short_prompts' parameter was introduced;
            #    when it is enabled and the prompt is short, stage 1 falls back to the
            #    raw user prompt instead of using the styled template.
            if respect_short_prompts and Style.is_short_prompt(original_prompt):
                str_for_stage1 = original_prompt
            else:
                str_for_stage1 = style.apply_to_prompt(original_prompt, palette=palette, slice=_SLICE_FOR_STAGE[1], default=styled_prompt)

        # extract the display names of the resolved style and palette
        style_name    = str(style.name)   if isinstance(style  , Style)   else ""
        palette_name  = str(palette.name) if isinstance(palette, Palette) else ""
        return io.NodeOutput( styled_prompt, str_for_stage1, str_for_stage3, style_name, palette_name, original_prompt )


    #__ VALIDATION ________________________________________
    @classmethod
    def validate_inputs(cls, **kwargs) -> bool | str:
        return True

