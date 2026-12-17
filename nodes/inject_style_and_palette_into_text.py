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

 ComfyUI V3 Schema oficial documentation:
 - https://docs.comfy.org/custom-nodes/v3_migration

"""
from comfy_api.latest         import io
from .core.style              import Style, StyleSet
from .core.palette            import Palette, PaletteSet
from .                        import widgets as zi
_SLICE_FOR_STAGE1 = 1
_SLICE_FOR_STAGE3 = 2


class InjectStyleAndPaletteIntoText(io.ComfyNode):
    xTITLE         = "Inject Style/Palette into Text"
    xDESCRIPTION   = (
        "Injects a visual style and a color palette into your base text to build a "
        "rich, ready-to-use prompt.\n\n"
        "Returns the final prompt together with its stage 1 and stage 3 variants. "
        "Leave both selectors on 'None' to pass the text through unchanged."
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
                                 tooltip="An optional multi-line string to customize existing styles. "
                                         "Each style definition must start with '>>>' followed by the "
                                         "style name, and then include its description on the next lines. "
                                         "The description should incorporate '{$@}' where the main text "
                                         "will be inserted.",
                                ),
                io.String.Input ("user_palettes",
                                 optional=True, multiline=True, force_input=True,
                                 tooltip="An optional multi-line string to customize existing palettes. "
                                         "Each palette definition must start with '>>>' followed by the "
                                         "palette name, and then include its description on the next lines. "
                                         "The description should incorporate '{$@}' where the main text "
                                         "will be inserted.",
                                ),
                zi.Style.Input  ("style",
                                 user_input="user_styles", style_marker=">>>", include_none=True,
                                 tooltip="The visual style to be injected to the text. "
                                ),
                zi.Palette.Input("palette",
                                 user_input="user_palettes", palette_marker=">>>", include_none=True,
                                 tooltip="The color palette to be injected to the text. "
                                ),
                io.String.Input ("string",
                                 multiline=True, dynamic_prompts=True,
                                 tooltip="The base text to be ???. "
                                ),
            ],
            outputs=[
                io.String.Output("STRING"         , tooltip="The final text with the selected style and palette applied."),
                io.String.Output("str_for_stage1" , tooltip="Text variant for stage 1. If the style defines multiple stages via slices, this is the stage 1 version; otherwise it is identical to STRING."),
                io.String.Output("str_for_stage3" , tooltip="Text variant for stage 3. If the style defines multiple stages via slices, this is the stage 3 version; otherwise it is identical to STRING."),
                io.String.Output("style_name"     , tooltip="Name of the visual style applied to the text."),
                io.String.Output("palette_name"   , tooltip="Name of the color palette applied to the text."),
                io.String.Output("original_string", tooltip="The input text exactly as received, before any style or palette injection."),
            ]
        )

    #__ FUNCTION __________________________________________
    @classmethod
    def execute(cls,
                string       : str,
                style        : str | Style      | None = None,
                palette      : str | Palette    | None = None,
                user_styles  : str | StyleSet   | None = None,
                user_palettes: str | PaletteSet | None = None,
                ) -> io.NodeOutput:
        original_string = string
        str_for_stage1  = string
        str_for_stage3  = string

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

        # apply the style template to the original string
        #  - the template may define several slices, one per generation stage,
        #    so each stage gets its own version of the prompt
        #  - if the template does not define a slice for a given stage,
        #    the slice 0 result is used as the default for that stage
        #  - note that slice 0 is always available: if the template does not
        #    define any slice, the whole template is used as slice 0
        if isinstance(style, Style):
            slice0_string  = style.apply_to_prompt(original_string, palette=palette, slice=0)
            str_for_stage1 = style.apply_to_prompt(original_string, palette=palette, slice=_SLICE_FOR_STAGE1, default=slice0_string)
            str_for_stage3 = style.apply_to_prompt(original_string, palette=palette, slice=_SLICE_FOR_STAGE3, default=slice0_string)

        # extract the display names of the resolved style and palette
        style_name    = str(style.name)   if isinstance(style  , Style)   else ""
        palette_name  = str(palette.name) if isinstance(palette, Palette) else ""
        return io.NodeOutput( slice0_string, str_for_stage1, str_for_stage3, style_name, palette_name, original_string )


    #__ VALIDATION ________________________________________
    @classmethod
    def validate_inputs(cls, **kwargs) -> bool | str:
        return True

