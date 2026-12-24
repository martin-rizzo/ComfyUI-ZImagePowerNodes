"""
File    : image_filter_stack_lab.py
Purpose : Node to apply simple post-processing filters to images using LAB color space
Author  : Martin Rizzo | <martinrizzo@gmail.com>
Date    : Nov 13, 2026
Repo    : https://github.com/martin-rizzo/ComfyUI-ZImagePowerNodes
License : MIT
- - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
                          ComfyUI-ZImagePowerNodes
     ComfyUI nodes designed to power the "Z-Image/Z-Image Turbo" models.
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

 ATTENTION:
  As a convention in this module, the Lab color space is handled as follows:
   - Tuple of 3 Tensors (ColorChannels): "L" is normalized to [0, 1].
   - Single Tensor                     : "L" uses the standard range of [0, 100].

"""
import time
import math
import torch
import kornia
import comfy.model_management
from torchvision.transforms.v2.functional import gaussian_blur
from torch                                import Tensor
from enum                                 import Enum
from typing                               import TypeAlias, NamedTuple
from comfy_api.latest                     import io
from .                                    import widgets as zi
ColorChannels: TypeAlias = tuple[Tensor, Tensor, Tensor]

MEASURE_TIME: bool = False
"""Flag to enable/disable timing measurements with console output."""


class Filter(Enum):
    """
    Enum representing available image processing filter effects.

    Members:
        NONE              : No filter effect is applied.
        COLOR             : Linear color level adjustment (saturation).
        COLOR_SHIFT       : Linear hue shift adjustment.
        COLOR_TWIST       : Hue shift that varies with pixel lightness.
        CHROMA_BLUR       : Gaussian blur applied exclusively to chrominance components.
        CONTRAST_Z        : Contrast-like correction, calibrated for Z-Image models.
        BRIGHTNESS_CURVE  : Brightness curve adjustment based on the initial slope at x=0.
        BRIGHTNESS_NOISE  : Gaussian noise added to the lightness channel to introduce grain.
        BRIGHTNESS_BLUR   : Gaussian blur applied exclusively to the lightness channel.
                            Positive values blur the image; negative values sharpen it.
        BRIGHTNESS_MIDFREQ: Gain applied to the mid-frequency band of the lightness channel,
                            enhancing (or removing) local contrast and mid-size detail.
    """
    NONE               = "none"
    COLOR              = "color"
    COLOR_SHIFT        = "color_shift"
    COLOR_TWIST        = "color_twist"
    CHROMA_BLUR        = "chroma_blur"
    CONTRAST_Z         = "contrast_z"
    BRIGHTNESS_CURVE   = "brightness_curve"
    BRIGHTNESS_NOISE   = "brightness_noise"
    BRIGHTNESS_BLUR    = "brightness_blur"
    BRIGHTNESS_MIDFREQ = "brightness_midfreq"


_AVAILABLE_FILTERS: list[str] = [f.value for f in Filter]
"""List of all available filter names."""


class FilterRange(NamedTuple):
    """
    Defines the valid range and default value for a filter parameter.

    Attributes:
        min_val: The minimum allowed value for the filter.
        default: The baseline value for the filter.
        max_val: The maximum allowed value for the filter.
    """
    min_val: float
    default: float
    max_val: float


FILTER_RANGES: dict[Filter, FilterRange] = {
    Filter.COLOR             : FilterRange( 0.200, 1.000, 2.100 ),
    Filter.COLOR_SHIFT       : FilterRange(  -15 ,    0 ,   15  ),
    Filter.COLOR_TWIST       : FilterRange(  -90 ,    0 ,   90  ),
    Filter.CHROMA_BLUR       : FilterRange(    0 ,    0 ,    5  ), #< chroma_blur should be deprecated
    Filter.CONTRAST_Z        : FilterRange( 0.300, 0.660, 1.100 ),
    Filter.BRIGHTNESS_CURVE  : FilterRange( 0.500, 1.000, 2.200 ),
    Filter.BRIGHTNESS_NOISE  : FilterRange(-0.005, 0.000, 0.005 ),
    Filter.BRIGHTNESS_BLUR   : FilterRange(-2.500, 0.000, 2.500 ),
    Filter.BRIGHTNESS_MIDFREQ: FilterRange( 0.000, 1.000, 3.000 ),
}
"""Mapping of filter enums to their (min_val, default, max_val) value ranges."""




class ImageFilterStackLAB(io.ComfyNode):
    xTITLE         = "Image Filter Stack [LAB]"
    xDESCRIPTION   = (
        "Applies a set of image processing filters for post-generation color "
        "correction and tone adjustment. Supports up to six simultaneous "
        "filtering layers that execute in sequence. Additionally includes an "
        "optional automatic contrast normalization pass. NOTE: This version of "
        "the node performs its internal operations in the LAB color space, "
        "which tends to produce better color tones."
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
            search_aliases=["filter", "color correction", "post processing", "lab", "tone", "saturation"],
            inputs=[
                io.Image.Input    ("image"
                                  ),
                io.String.Input   ("settings",
                                   optional=True, multiline=True, force_input=True,
                                   tooltip="A string listing variables and their values for each filter you wish to customize.",
                                  ),

                io.Boolean.Input  ("enable_auto_contrast", default=False,
                                   tooltip="When enabled, automatically adjusts the dynamic range of the "
                                           "image to fix washed-out tones and optimize contrast boundaries."
                                  ),

                zi.Separator.Input("divider", mode="divider"),#====================================

                io.Boolean.Input  ("enable_filters", default=True,
                                   tooltip="When enabled, applies the color correction filters configured below. "
                                           "If disabled, all filter selections and adjustments are bypassed."
                                  ),

                zi.Separator.Input("spacer1", mode="spacer", height=4),#===========================

                io.Combo.Input    ("filter1",
                                   options=_AVAILABLE_FILTERS, default=Filter.NONE,
                                   tooltip="The first color correction filter to apply to the resulting image."
                                  ),
                io.Float.Input    ("filter1_tweak",
                                   default=0.0, min=-0.5, max=0.5, step=0.1, round=0.1,
                                   tooltip="The fine-tuning control for the filter. "
                                           "Range is -0.5 to 0.5, with 0.0 as the ideal baseline balance. "
                                  ),

                zi.Separator.Input("spacer2", mode="spacer", height=6),#===========================

                io.Combo.Input    ("filter2",
                                   options=_AVAILABLE_FILTERS, default=Filter.NONE,
                                   tooltip="The second color correction filter to apply to the resulting image."
                                  ),
                io.Float.Input    ("filter2_tweak",
                                   default=0.0, min=-0.5, max=0.5, step=0.1, round=0.1,
                                   tooltip="The fine-tuning control for the filter. "
                                           "Range is -0.5 to 0.5, with 0.0 as the ideal baseline balance. "
                                  ),

                zi.Separator.Input("spacer3", mode="spacer", height=6),#===========================

                io.Combo.Input    ("filter3",
                                   options=_AVAILABLE_FILTERS, default=Filter.NONE,
                                   tooltip="The third color correction filter to apply to the resulting image."
                                  ),
                io.Float.Input    ("filter3_tweak",
                                   default=0.0, min=-0.5, max=0.5, step=0.1, round=0.1,
                                   tooltip="The fine-tuning control for the filter. "
                                           "Range is -0.5 to 0.5, with 0.0 as the ideal baseline balance. "
                                  ),

                zi.Separator.Input("spacer4", mode="spacer", height=6),#===========================

                io.Combo.Input    ("filter4",
                                   options=_AVAILABLE_FILTERS, default=Filter.NONE,
                                   tooltip="The fourth color correction filter to apply to the resulting image."
                                  ),
                io.Float.Input    ("filter4_tweak",
                                   default=0.0, min=-0.5, max=0.5, step=0.1, round=0.1,
                                   tooltip="The fine-tuning control for the filter. "
                                           "Range is -0.5 to 0.5, with 0.0 as the ideal baseline balance. "
                                  ),

                zi.Separator.Input("spacer5", mode="spacer", height=6),#===========================

                io.Combo.Input    ("filter5",
                                   options=_AVAILABLE_FILTERS, default=Filter.NONE,
                                   tooltip="The fifth color correction filter to apply to the resulting image."
                                  ),
                io.Float.Input    ("filter5_tweak",
                                   default=0.0, min=-0.5, max=0.5, step=0.1, round=0.1,
                                   tooltip="The fine-tuning control for the filter. "
                                           "Range is -0.5 to 0.5, with 0.0 as the ideal baseline balance. "
                                  ),

                zi.Separator.Input("spacer6", mode="spacer", height=6),#===========================

                io.Combo.Input    ("filter6",
                                   options=_AVAILABLE_FILTERS, default=Filter.NONE,
                                   tooltip="The sixth color correction filter to apply to the resulting image."
                                  ),
                io.Float.Input    ("filter6_tweak",
                                   default=0.0, min=-0.5, max=0.5, step=0.1, round=0.1,
                                   tooltip="The fine-tuning control for the filter. "
                                           "Range is -0.5 to 0.5, with 0.0 as the ideal baseline balance. "
                                  ),

            ],
            outputs=[
                io.Image.Output(tooltip="The final filtered image."),
            ],
        )

    #__ FUNCTION __________________________________________
    @classmethod
    def execute(cls,
                image               : Tensor,
                enable_auto_contrast: bool,
                enable_filters      : bool,
                filter1             : str,
                filter1_tweak       : float,
                filter2             : str,
                filter2_tweak       : float,
                filter3             : str,
                filter3_tweak       : float,
                filter4             : str,
                filter4_tweak       : float,
                filter5             : str,
                filter5_tweak       : float,
                filter6             : str,
                filter6_tweak       : float,
                settings            : dict[str,str] | str | None = None,
                use_vae_device      : bool                       = True,
                divider=None, spacer1=None, spacer2=None, spacer3=None, spacer4=None, spacer5=None, spacer6=None,
                ):
        # round float values to 1 decimal place
        filter1_tweak = round(filter1_tweak, 1)
        filter2_tweak = round(filter2_tweak, 1)
        filter3_tweak = round(filter3_tweak, 1)
        filter4_tweak = round(filter4_tweak, 1)
        filter5_tweak = round(filter5_tweak, 1)
        filter6_tweak = round(filter6_tweak, 1)
        input_device = image.device
        color_device = comfy.model_management.vae_device() if use_vae_device else input_device
        color_space  = 'rgb'

        # if settings were provided as a string,
        # convert them to a dictionary of string key-value pairs
        if isinstance(settings,str):
            d: dict[str,str] = {}
            for line in settings.strip().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    d[key.strip()] = value.strip()
            settings = d


        total_time = _measure_time()

        # convert images to shape [B, C, H, W] compatible with torchvision & kornia.
        # additionally, we clone it to allow free 'in-place' modifications without altering the original.
        input_convert_time = _measure_time()
        image = image.permute(0, 3, 1, 2).clone(memory_format=torch.contiguous_format).to(color_device)
        _measure_time(input_convert_time, "input conversion")

        # restrict values to [0,1] via contrast adjustment or direct clamping
        auto_contrast_time = _measure_time()
        if enable_auto_contrast:  image = _stretch_contrast(image)
        else:                     image.clamp_(0.0, 1.0)
        _measure_time(auto_contrast_time, "auto contrast")

        # apply filters, which may modify the color space of the images
        channels : ColorChannels | Tensor = image
        if enable_filters:
            channels, color_space = cls.apply_filter_to_channels(channels, color_space, filter_to_apply=filter1, value=filter1_tweak*2, settings=settings)
            channels, color_space = cls.apply_filter_to_channels(channels, color_space, filter_to_apply=filter2, value=filter2_tweak*2, settings=settings)
            channels, color_space = cls.apply_filter_to_channels(channels, color_space, filter_to_apply=filter3, value=filter3_tweak*2, settings=settings)
            channels, color_space = cls.apply_filter_to_channels(channels, color_space, filter_to_apply=filter4, value=filter4_tweak*2, settings=settings)
            channels, color_space = cls.apply_filter_to_channels(channels, color_space, filter_to_apply=filter5, value=filter5_tweak*2, settings=settings)
            channels, color_space = cls.apply_filter_to_channels(channels, color_space, filter_to_apply=filter6, value=filter6_tweak*2, settings=settings)

        # convert back to a single tensor in RGB color space.
        # and return to [B, H, W, C] shape, which is compatible with ComfyUI.
        output_convert_time = _measure_time()
        image = _as_rgb_tensor(channels, input_color_space = color_space, denormalize_lab = True)
        image = image.permute(0, 2, 3, 1).contiguous()
        _measure_time(output_convert_time, "output conversion")

        # restrict values to [0,1]
        image = image.clamp_(0.0, 1.0).to(input_device)

        _measure_time(total_time, "TOTAL")
        return (image, )


    #__ internal functions ________________________________

    @staticmethod
    def apply_filter_to_channels(channels        : Tensor | ColorChannels,
                                 color_space     : str,
                                 filter_to_apply : str | Filter,
                                 value           : float,
                                 settings        : dict[str, str] | None,
                                 ) -> tuple[Tensor | ColorChannels, str]:
        if isinstance(filter_to_apply,str):
            filter_to_apply = Filter(filter_to_apply)

        result      = (channels, color_space)
        filter_time = _measure_time()

        if filter_to_apply == Filter.NONE:
            pass


        elif filter_to_apply == Filter.COLOR:

            filter_range = _read_range_from_settings("color", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            channels = _lab_adjust_chrominance(channels,
                            saturation_factor = filter_value,
                            input_color_space = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.COLOR_SHIFT:

            filter_range = _read_range_from_settings("color_shift", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            channels = _lab_adjust_chrominance(channels,
                            hue_shift_degrees = filter_value,
                            input_color_space = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.COLOR_TWIST:

            filter_range = _read_range_from_settings("color_twist", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            channels = _lab_adjust_chrominance(channels,
                            hue_twist_degrees = filter_value,
                            input_color_space = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.CHROMA_BLUR:

            filter_range = _read_range_from_settings("chroma_blur", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            channels = _lab_adjust_chrominance(channels,
                            chroma_blur       = filter_value,
                            input_color_space = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.CONTRAST_Z:

            filter_range = _read_range_from_settings("contrast_z", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            pivot        = _read_tuple_from_settings("contrast_z_pivot", settings, length=1, default=(0.25,))
            channels = _lab_adjust_lightness(channels,
                            lightness_scurve_slope = filter_value,
                            lightness_scurve_pivot = pivot[0],
                            input_color_space      = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.BRIGHTNESS_CURVE:

            filter_range = _read_range_from_settings("brightness_curve", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            channels = _lab_adjust_lightness(channels,
                            lightness_x0_slope = filter_value,
                            input_color_space  = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.BRIGHTNESS_NOISE:

            filter_range = _read_range_from_settings("brightness_noise", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            channels = _lab_adjust_lightness(channels,
                            lightness_noise   = filter_value,
                            input_color_space = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.BRIGHTNESS_BLUR:

            filter_range = _read_range_from_settings("brightness_blur", settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            channels = _lab_adjust_lightness(channels,
                            lightness_blur    = filter_value,
                            input_color_space = color_space)
            result = (channels, 'lab')


        elif filter_to_apply == Filter.BRIGHTNESS_MIDFREQ:

            filter_range = _read_range_from_settings("brightness_midfreq"   , settings, default=FILTER_RANGES[filter_to_apply])
            filter_value = _bipolar_lerp(value, filter_range.min_val, filter_range.default, filter_range.max_val)
            midfreq_r1   = _read_tuple_from_settings("brightness_midfreq_r1", settings, length=1, default=(1.5,))
            midfreq_r2   = _read_tuple_from_settings("brightness_midfreq_r2", settings, length=1, default=(4.5,))
            channels = _lab_adjust_lightness(channels,
                            lightness_midfreq    = filter_value,
                            lightness_midfreq_r1 = midfreq_r1[0],
                            lightness_midfreq_r2 = midfreq_r2[0],
                            input_color_space    = color_space)
            result = (channels, 'lab')

        else:
            raise ValueError(f'Invalid filter: {filter_to_apply.value}')

        _measure_time(filter_time, filter_to_apply.name)
        return result


#========================= COLOR SPACE CONVERSIONS =========================#

def _as_lab_channels(channels: Tensor | ColorChannels,
                     *,
                     input_color_space: str  = "rgb",
                     normalize_lab    : bool = False
                     ) -> ColorChannels:
    """
    Converts an image into a tuple of Lab components (L, a, b).

    Note that the returned components may share memory with the input `channels`,
    therefore, in-place modifications to the returned components can indirectly
    affect the original `channels`.

    Args:
        channels          : The image channels, represented as a single tensor or a tuple of three tensors.
        input_color_space : The color space of the input channels. Defaults to "rgb".
        normalize_lab     : If True, scales the L component of the Lab channels from [0, 100] to [0, 1].

    Returns:
        A tuple of three tensors representing the 'L', 'a', and 'b' components of the image.
        Each tensor has the shape [B, 1, H, W]
    """
    if isinstance(channels,tuple) and input_color_space == "lab":
        return channels

    # ensure input is a tensor
    input_tensor : Tensor
    if isinstance(channels,torch.Tensor):
        input_tensor = channels
    elif isinstance(channels,tuple):
        input_tensor = torch.cat([channels[0], channels[1], channels[2]], dim=1)

    # convert to Lab
    lab_tensor : Tensor
    if   input_color_space == "rgb": lab_tensor = kornia.color.rgb_to_lab(input_tensor)
    elif input_color_space == "hsv": lab_tensor = kornia.color.rgb_to_lab(kornia.color.hsv_to_rgb(input_tensor))
    elif input_color_space == "lab": lab_tensor = input_tensor
    else:
        raise ValueError(f"Unsupported input_color_space: {input_color_space}")

    # return a tuple with each Lab component,
    # normalizing the 'L' component if required
    L, a, b = torch.split(lab_tensor, 1, dim=1)
    if normalize_lab:
        L.mul_(0.01)
    return (L,a,b)


def _as_rgb_tensor(channels: Tensor | ColorChannels,
                   *,
                   input_color_space: str  = "lab",
                   denormalize_lab  : bool = False
                   ) -> Tensor:
    """
    Converts image channels into a single RGB tensor.

    Note that the returned tensor may share memory with the input `channels`,
    therefore, in-place modifications to the returned tensor can indirectly
    affect the original `channels`.

    Args:
        channels         : The image channels, represented as a single tensor or a tuple of three tensors.
        input_color_space: The color space of the input channels. Defaults to "lab".
        denormalize_lab  : If True, scales the L component of LAB channels from [0, 1] back to [0, 100].

    Returns:
        A single tensor representing the image in RGB format.
        If the input is already an RGB tensor, it is returned directly.
    """
    if isinstance(channels,Tensor) and input_color_space == "rgb":
        return channels

    # LAB tuples have the 'L' component normalized to [0, 1].
    # If the user requests denormalization, it must be multiplied by 100.
    if denormalize_lab and isinstance(channels,tuple) and input_color_space == "lab":
        channels[0].mul_(100)

    # concatenate channel dimensions if necessary
    tensor : Tensor
    if isinstance(channels,tuple): tensor = torch.cat(channels, dim=1)
    else:                          tensor = channels

    # convert to RGB if necessary
    if   input_color_space == "rgb": return tensor
    elif input_color_space == "hsv": return kornia.color.hsv_to_rgb(tensor)
    elif input_color_space == "lab": return kornia.color.lab_to_rgb(tensor)
    else:
        raise ValueError(f"Unsupported input_color_space: {input_color_space}")


#============================ IMAGE ADJUSTMENTS ============================#

_MAX_QUANTILE_SAMPLES = 4_000_000
"""Maximum number of pixels sampled per image when computing quantiles.

`torch.quantile()` cannot process tensors larger than 16 million elements and
becomes progressively slower as the sample count grows. To keep the histogram
stretch both fast and memory-safe, `_stretch_contrast()` reads only a strided
subset of each image, never exceeding this many samples. The value is large
enough to keep the estimated quantiles accurate, while staying well below the
hard limit imposed by PyTorch.
"""

def _stretch_contrast(image: Tensor,
                      *,
                      q_lower       : float = 0.001,
                      q_upper       : float = 0.999,
                      stretch_factor: float = 1.0,
                      ) -> Tensor:
    """
    Expands the dynamic range of a batch of images by stretching the histogram.

    This function calculates the lower and upper quantiles of the pixel values
    and linearly scales the image data to the [0.0, 1.0] range. Operations are
    performed in-place for memory efficiency, so the input tensor may be modified
    directly.

    Args:
        image:   The input tensor with shape [B, C, H, W] containing pixel values
                 normalized in the range [0.0, 1.0]. Note that this tensor is
                 modified in-place for memory efficiency.
        q_lower: The lower quantile threshold (e.g., 0.001 for the bottom 0.1% of values).
        q_upper: The upper quantile threshold (e.g., 0.999 for the top 0.1% of values).
        stretch_factor: The optional strength of the stretched result.
                        Values from 0.0 to 1.0 linearly interpolate between the original
                        and the stretched contrast (0.0 = original, 1.0 = fully stretched).

    Returns:
        A tensor with the same shape as the input, containing the contrast-stretched pixel values.
    """
    b = image.shape[0]
    if b == 0 or stretch_factor <= 0.0:
        return image

    original = image.clone() if stretch_factor < 1.0 else None

    # calculates both quantiles in a single call -> shape [2, B]
    q            = torch.tensor([q_lower, q_upper], device=image.device, dtype=image.dtype)
    flat         = image.reshape(b, -1)
    if flat.shape[1] > _MAX_QUANTILE_SAMPLES:
        step = (flat.shape[1] + _MAX_QUANTILE_SAMPLES - 1) // _MAX_QUANTILE_SAMPLES
        flat = flat[:, ::step]

    quantiles = torch.quantile(flat, q, dim=1)
    low_vals  = quantiles[0].view(b, 1, 1, 1)
    high_vals = quantiles[1].view(b, 1, 1, 1)

    # calculate the range of values for each image and stretch it to [0,1]
    # (in-place operations to save memory and bandwidth)
    inv_range = (high_vals - low_vals).clamp(min=1e-7).reciprocal_()
    image.sub_(low_vals).mul_(inv_range).clamp_(0.0, 1.0)

    # the lerp below only runs when 0.0 < stretch_factor < 1.0, since:
    #  - 0.0 or negative values already returned the image unmodified
    #  - 1.0 or greater leave `original` as None
    if original is not None:
        image = torch.lerp(original, image, stretch_factor)

    return image


def _lab_adjust_chrominance(image: Tensor | ColorChannels,
                            *,
                            hue_shift_degrees: float =   0.0,
                            hue_twist_degrees: float =   0.0,
                            saturation_factor: float =   1.0,
                            saturation_gamma : float =   1.0,
                            chroma_blur      : float =   0.0,
                            input_color_space: str   = "rgb",
                            ) -> ColorChannels:
    """
    Adjusts the chrominance (color) components of an image in the LAB color space.

    This function processes the 'a' and 'b' channels to apply various color adjustments,
    including hue shifting, hue twisting, saturation scaling, gamma correction, and
    chroma blurring. The 'L' (lightness) channel is preserved throughout the process.

    Args:
        image             : The input image channels, either as a single tensor or a tuple of three tensors.
        hue_shift_degrees : Global rotation angle (in degrees) applied to the a-b chrominance plane.
        hue_twist_degrees : Spatially varying rotation angle (in degrees) that modulates hue based on lightness.
        saturation_factor : Linear scaling factor for the a and b channels. 1.0 means no change.
        saturation_gamma  : Non-linear power factor applied to chroma magnitude. 1.0 disables gamma correction.
        chroma_blur       : Standard deviation for the Gaussian blur applied to the a and b channels. 0.0 disables blurring.
        input_color_space : The color space of the input channels. Defaults to "rgb".

    Returns:
        A tuple of three tensors (L, a, b) representing the adjusted chrominance components.
        Following the convention of this module, the returned Lab tuple always has L normalized to [0,1].
    """
    #print("##>>> image device:", image[0].device.type if isinstance(image,tuple) else image.device.type)

    # ensure Lab components for internal processing; 'L' is normalized to [0,1]
    L, a, b = _as_lab_channels(image, input_color_space=input_color_space, normalize_lab=True)

    # this path applies "hue_shift" when hue_twist == 0.0;
    # it is very fast since it does not need to compute tensor maps for sine and cosine
    if hue_shift_degrees != 0.0 and hue_twist_degrees == 0.0:
        theta = math.radians(hue_shift_degrees)
        cos_t = math.cos(theta)
        sin_t = math.sin(theta)

        a_sin_t = a * sin_t
        a.mul_(cos_t).sub_(b*sin_t)  # a = a * cos - b      * sin
        b.mul_(cos_t).add_(a_sin_t)  # b = b * cos + a_orig * sin

    # this path applies the combined effect of "hue_shift + hue_twist";
    # it is slightly slower and activates with a non-zero hue_twist value.
    if hue_twist_degrees != 0.0:
        shift_r = math.radians(hue_shift_degrees)
        twist_r = math.radians(hue_twist_degrees)

        # spatial theta based on L: (L * 2.0 - 1.0) * twist_r + shift_r
        theta = L.mul(2.0).sub_(1.0).mul_(twist_r).add_(shift_r)
        cos_t = torch.cos(theta)
        sin_t = torch.sin(theta)

        # vectorized spatial rotation (cos_t and sin_t are tensors [B, 1, H, W])
        a_sin_t = a * sin_t
        a.mul_(cos_t).sub_(b*sin_t)
        b.mul_(cos_t).add_(a_sin_t)


    if saturation_factor != 1.0:
        a.mul_(saturation_factor)
        b.mul_(saturation_factor)

    if saturation_gamma != 1.0 and saturation_gamma > 0.0:
        original_chroma = torch.sqrt(a**2 + b**2 + 1e-8)
        chroma = torch.pow(original_chroma, 1.0 / saturation_gamma)
        scale_ratio = chroma / original_chroma
        a.mul_(scale_ratio)
        b.mul_(scale_ratio)

    if chroma_blur > 0.0:
        sigma       = float(chroma_blur)
        kernel_size = int(2 * round(3 * sigma) + 1)
        kernel_size = max(3, kernel_size | 1)

        # concatenate a and b into [B, 2, H, W] and apply gaussian_blur in a single step
        ab = torch.cat([a, b], dim=1)
        ab = gaussian_blur(ab, kernel_size=[kernel_size, kernel_size], sigma=[sigma, sigma])
        a, b = ab.chunk(2, dim=1)

    return L, a, b


def _lab_adjust_lightness(image: Tensor | ColorChannels,
                          *,
                          lightness_scurve_slope : float =  0.0,
                          lightness_scurve_pivot : float =  0.5,
                          lightness_x0_slope     : float =  1.0,
                          lightness_noise        : float =  0.0,
                          lightness_blur         : float =  0.0,
                          lightness_midfreq      : float =  1.0,
                          lightness_midfreq_r1   : float =  1.5,
                          lightness_midfreq_r2   : float =  4.5,
                          lightness_target       : float = -1.0,
                          input_color_space      : str   = "rgb",
                          ) -> ColorChannels:
    """
    Adjusts the lightness (L) component of an image in the LAB color space.

    This function processes the 'L' channel to apply various lightness adjustments, including
    S-curve mapping, initial slope modification, Gaussian blurring / unsharp-mask sharpening,
    and global target mean adjustment.
    The 'a' and 'b' (chrominance) channels are preserved throughout the process.

    Args:
        image                   : The input image channels, either as a single tensor or a tuple of three tensors.
        lightness_scurve_slope  : Controls the steepness of the S-curve mapping around the pivot point.
        lightness_scurve_pivot  : Pivot point (0.0 to 1.0) around which the S-curve bends.
        lightness_x0_slope      : Controls the initial slope of the lightness curve at x=0.
        lightness_noise         : Standard deviation of the Gaussian noise added to the L channel. 0.0 = no noise is applied.
        lightness_blur          : Radius (in pixels) of the Gaussian blur applied to the L channel. 0.0 disables the effect.
                                  Positive values blur the image; negative values apply a sharpening effect.
        lightness_midfreq       : Gain multiplier applied to the mid-frequency lightness band
                                  (difference between fine and mid Gaussian blurs). 1.0 = no change;
                                  0.0 removes the mid-frequency band (leaving low + high bands).
        lightness_midfreq_r1    : Fine Gaussian blur radius (in pixels) defining the upper bound of the
                                  mid-frequency band (e.g., ~1-2 px for fine detail separation).
        lightness_midfreq_r2    : Mid Gaussian blur radius (in pixels) defining the lower bound of the
                                  mid-frequency band (e.g., ~3-5 px for broader structure separation).
        lightness_target        : Target mean lightness value. Negative values disable target adjustment.
        input_color_space       : The color space of the input channels. Defaults to "rgb".

    Returns:
        A tuple of three tensors (L, a, b) representing the adjusted lightness components.
        Following the convention of this module, the returned Lab tuple always has L normalized to [0,1].
    """
    #print("##>>> image device:", image[0].device.type if isinstance(image,tuple) else image.device.type)

    # ensure Lab components for internal processing; 'L' is normalized to [0,1]
    L, a, b = _as_lab_channels(image, input_color_space=input_color_space, normalize_lab=True)

    if lightness_scurve_slope > 0.0 and lightness_scurve_slope != 1.0:
        pivot         = float(lightness_scurve_pivot)
        pivot_slope   = float(lightness_scurve_slope)
        curvature_pow = 8.0

        if pivot == 0.5:
            # applies a symmetric S-curve to luminance L (pivot = 0.5)
            #   - normalize to [-1, 1] :  x = 2 * (L - 0.5)
            #   - blend power & linear :  y = sgn(x) * lerp(|x|^curvature_pow, |x|, pivot_slope)
            #   - denormalize to [0, 1]:  L_out = 0.5 * y + 0.5
            L.sub_(0.5).mul_(2.0)
            midtone_deviation = L.abs()
            L = torch.lerp(midtone_deviation.pow(curvature_pow), midtone_deviation, pivot_slope).copysign_(L).mul_(0.5).add_(0.5)

        else:
            # applies a piecewise S-curve to luminance L (with any pivot)
            #   x0 = pivot
            #   s  = pivot_slope
            #   p  = curvature_pow
            #   - left branch  (L <= x0): t = max(0, (x0 - L) / x0)        ->  L_left  = x0 * (1 - lerp(t^p, t, s))
            #   - right branch (L >  x0): u = max(0, (L - x0) / (1 - x0))  ->  L_right = x0 + (1 - x0) * lerp(u^p, u, s)
            #   - combine branches      : L_out = L_left if L <= x0 else L_right   (p = curvature_pow, s = pivot_slope)

            x0             = max(1e-6, min(1.0 - 1e-6, pivot))
            inv_x0         = 1.0 / x0
            inv_1_minus_x0 = 1.0 / (1.0 - x0)

            # left branch: values <= x0
            t    = ((x0 - L) * inv_x0).clamp_(min=0.0)
            left = torch.lerp(t.pow(curvature_pow), t, pivot_slope).mul_(-x0).add_(x0)
            del t

            # right branch: values > x0
            u     = ((L - x0) * inv_1_minus_x0).clamp_(min=0.0)
            right = torch.lerp(u.pow(curvature_pow), u, pivot_slope).mul_(1.0 - x0).add_(x0)
            del u

            L = torch.where(L <= x0, left, right)


    if lightness_x0_slope != 1.0:
        # apply schlick's rational curve to the normalized L component in [0, 1];
        # compresses highlights if p > 1.0 (or shadows if p < 1.0)
        # y = (p * x) / (1 + (p - 1) * x)
        L = (lightness_x0_slope * L) / (1.0 + (lightness_x0_slope - 1.0) * L)

    if lightness_noise != 0.0:
        L = (L + torch.randn_like(L) * lightness_noise)

    if lightness_blur != 0.0:
        radius      = abs(float(lightness_blur))
        sigma       = radius / 3.0
        kernel_size = max(3, int(2 * round(radius) + 1) | 1)
        blurred = gaussian_blur(L, kernel_size=[kernel_size, kernel_size], sigma=[sigma, sigma])
        if lightness_blur > 0.0:
            L = blurred
        else:
            amount = 0.75
            L = torch.clamp(L + amount * (L - blurred), 0.0, 1.0)

    if lightness_midfreq != 1.0 and lightness_midfreq_r1 != lightness_midfreq_r2:

        # if the radii come inverted, swap them to keep r1 <= r2
        radius_fine = abs(float(lightness_midfreq_r1))
        radius_mid  = abs(float(lightness_midfreq_r2))
        if radius_fine > radius_mid:
            radius_fine, radius_mid = radius_mid, radius_fine

        # standard pixel-radius to sigma conversion (3-sigma rule);
        # max(..., 0.1) guards against a zero radius
        sigma_fine  = max(radius_fine / 3.0, 0.1)
        sigma_mid   = max(radius_mid  / 3.0, 0.1)

        # odd kernel size covering the full diameter (left radius + center + right radius)
        k_fine = max(3, int(2 * round(radius_fine) + 1) | 1)
        k_mid  = max(3, int(2 * round(radius_mid)  + 1) | 1)

        # 1. gaussian blurs
        blur_fine = gaussian_blur(L, kernel_size=[k_fine, k_fine], sigma=[sigma_fine, sigma_fine])
        blur_mid  = gaussian_blur(L, kernel_size=[k_mid , k_mid ], sigma=[sigma_mid, sigma_mid])

        # 2. band separation
        freq_high = L - blur_fine        # details <= px_fine (1-2 px)
        freq_mid  = blur_fine - blur_mid # details between px_fine and px_mid (3-5 px)
        freq_low  = blur_mid             # low frequencies (> px_mid)

        # 3. reconstruction
        L = freq_low + (freq_mid * lightness_midfreq) + freq_high

    if lightness_target >= 0.0:
        L_mean = torch.mean(L, dim=(2, 3), keepdim=True)
        L_mean = torch.clamp(L_mean, min=1e-5)
        L = L * (lightness_target / L_mean)

    return L, a, b


#============================ HELPER FUNCTIONS =============================#

def _bipolar_lerp(factor: float, negative: float, neutral: float, positive: float, /) -> float:
    """
    Performs linear interpolation between `negative` and `positive` values, using `neutral` as pivot point.

    Args:
        factor   : Interpolation factor in the range [-1, 1].
        negative : The lower bound value       (used when factor is -1).
        neutral  : The pivot or baseline value (used when factor is  0).
        positive : The upper bound value       (used when factor is  1).

    Returns:
        The interpolated float value based on the given factor and bounds.
    """
    slope: float = (positive - neutral) if factor >= 0 else (neutral - negative)
    return neutral + factor * slope


def _read_tuple_from_settings(varname : str,
                              settings: dict[str, str] | None,
                              /,*,
                              length : int,
                              default: tuple[float, ...],
                              ) -> tuple[float, ...]:
    """
    Reads a tuple of floats from the settings dictionary.

    The value stored under `varname` is expected to be a comma-separated string of numbers,
    optionally wrapped in parentheses (e.g., "(-1.0, 0.0, 1.0)"). The string must contain
    at least `length` numbers; any extra numbers beyond `length` are discarded.

    The function falls back to `default` whenever the input cannot be used, that is:
    when the key is missing, when there are fewer than `length` numbers, when any
    number cannot be parsed as a float, or when any number is not finite (NaN or Inf).

    Args:
        varname  : The key to look up in the settings dictionary.
        settings : A dictionary of string key-value pairs, or None.
        length   : The number of elements to read (and return). Must be non-negative.
        default  : The fallback tuple returned when the value is missing or invalid.

    Returns:
        A tuple of exactly `length` finite floats, or `default` if the value is missing or invalid.

    Raises:
        ValueError: If `length` is negative, or if `default` does not contain exactly `length` elements.
    """
    if length < 0:
        raise ValueError("length must be non-negative")
    if len(default) != length:
        raise ValueError(f"default tuple must contain exactly {length} element(s), got {len(default)}")

    raw_value = settings.get(varname) if isinstance(settings, dict) else None
    if not isinstance(raw_value, str):
        return default

    cleaned = raw_value.strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = cleaned[1:-1]

    parts = cleaned.split(",") if cleaned.strip() else []
    if len(parts) < length:
        return default

    try:
        parsed = tuple(float(p.strip()) for p in parts[:length])
    except ValueError:
        return default

    if any(not math.isfinite(val) for val in parsed):
        return default

    return parsed


def _read_range_from_settings(varname : str,
                              settings: dict[str, str] | None,
                              /,*,
                              default : FilterRange = FilterRange(-1.0, 0.0, 1.0),
                              ) -> FilterRange:
    """
    Retrieves a FilterRange from the settings dictionary for a given variable name.

    The function attempts to parse a comma-separated string (e.g., "-1.0,0.0,1.0")
    from the settings dictionary. If the string is valid and contains at least 3
    numbers, it returns those first 3 numbers as a FilterRange. Otherwise, it
    falls back to the provided `default` value.

    Args:
        varname  : The key to look up in the settings dictionary.
        settings : A dictionary of string key-value pairs, or None.
        default  : The fallback FilterRange to return if parsing fails or the key is missing.

    Returns:
        A FilterRange representing the parsed values, or the default FilterRange.
    """
    parsed = _read_tuple_from_settings(varname, settings, length=3, default=default)
    return FilterRange(*parsed)


def _measure_time(mtime         : float | None = None,
                  operation_name: str   | None = None
                  ) -> float | None:
    """
    Measures and prints the elapsed time for a specific operation.

    When called without arguments, it records the current time and returns it.
    When called with a previously returned time, it calculates the elapsed time
    and prints it to the console.

    Args:
        mtime:          The timestamp to measure from.
        operation_name: An optional label to append to the printed time output.

    Returns:
        The current timestamp if `mtime` is not specified;
        Use the returned timestamp for subsequent calls to measure elapsed time.

    Example:
        >>> optime = _measure_time()
        >>> # ... some operation ...
        >>> _measure_time(optime, "My Operation")
        ##>>> Time:   12.34 ms | My Operation
    """
    if not MEASURE_TIME:
        return None

    if mtime is None:
        return time.perf_counter()

    elapsed_ms = (time.perf_counter() - mtime) * 1000
    label      = f" | {operation_name}" if operation_name else ""
    print(f"##>>> Time: {elapsed_ms:>8.2f} ms{label}")
    return None
