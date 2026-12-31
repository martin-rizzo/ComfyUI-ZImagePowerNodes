"""
File    : zsampler_turbo_X22.py
Purpose : Experimental version node for denoising latent images with "Z-Sampler Turbo" (third Gen).
Author  : Martin Rizzo | <martinrizzo@gmail.com>
Date    : Dec 27, 2026
Repo    : https://github.com/martin-rizzo/ComfyUI-ZImagePowerNodes
License : MIT
- - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
                          ComfyUI-ZImagePowerNodes
         ComfyUI nodes designed specifically for the "Z-Image" model.
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

  ComfyUI V3 schema documentation can be found here:
  - https://docs.comfy.org/custom-nodes/v3_migration

_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
"""
import math
from typing                        import Any
from comfy_api.latest              import io
from .                             import widgets as zi
from .core.progress_bar            import ProgressPreview
from .core.zsampler_turbo_core     import zsampler_turbo_core
from .core.zsampler_turbo_corehelp import EulerAss, DPMPP_SDEss
_SPECTRAL_TILTS_BY_NAME = {
    "none"       : (   "", ( 0.0,  0.0), 1.0),
    "stage3_H"   : (  "3", (-0.3, -0.3), 1.0),
    "stages12x_H": ("12x", ( 0.2, -0.9), 0.7),
    "stages12x_l": ("12x", ( 0.2, -2.0), 0.8),
    "stages123_H": ("123", ( 0.2, -0.9), 0.7),
}
_SAMPLING_SCALES_BY_NAME = {
    "none"       : (1.00, 1.00, 1.00),
    "max_speed"  : (0.25, 0.50, 0.75),
    "max_quality": (0.50, 0.75, 1.00),
}
_INITIAL_BIAS_RANGE     = ( 0.00, 1.80, 3.60)
_INITIAL_OVERDOSE_RANGE = (-0.10, 0.23, 0.56)



class ZSamplerTurboX22(io.ComfyNode):
    xTITLE         = "Z-Sampler Turbo ^X2.2"
    xDESCRIPTION   = (
        "Experimental new version of Z-Sampler Turbo. It takes a Z-Image Turbo model, "
        "an initial latent image, and prompt/conditioning to produce a denoised latent "
        "output, which can then be decoded into the final image. "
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
                io.Latent.Input      ("latent_input",
                                      tooltip="The initial latent image to be denoised; usually an 'Empty Latent' for "
                                              "text-to-image tasks or an encoded image for image-to-image processing. ",
                                     ),
                io.Model.Input       ("model",
                                      tooltip="The Z-Image Turbo model used for denoising the latent image. "
                                     ),
                io.Conditioning.Input("positive",
                                      tooltip="The main prompt/conditioning used to guide the generation process "
                                              "toward the desired content. ",
                                     ),
                io.Conditioning.Input("positive_stg2",
                                      optional=True,
                                      tooltip="This input is optional and can remain disconnected. It allows "
                                              "specifying a different prompt/conditioning for the second stage "
                                              "of the denoising process. ",
                                     ),
                io.Conditioning.Input("positive_stg3",
                                      optional=True,
                                      tooltip="This input is optional and can remain disconnected. It allows "
                                              "specifying a different prompt/conditioning for the third stage "
                                              "of the denoising process. ",
                                     ),
                io.String.Input      ("settings",
                                      optional=True, multiline=True, force_input=True,
                                      tooltip="This input is optional and can remain disconnected. It allows "
                                              "connecting a multiline text node where each line follows the "
                                              "'varname = value' format, letting you override the internal "
                                              "settings used by this node. ",
                                     ),
                io.Int.Input         ("seed",  default=1,
                                      min=1, max=0xffffffffffffffff, control_after_generate=True,
                                      tooltip="The seed used for the random noise generator, ensuring the same "
                                              "result is produced with the same value. ",
                                     ),
                io.Int.Input         ("steps",  default=8,
                                      min=2, max=14, step=1,
                                      tooltip="Number of iterations to perform during the denoising process.",
                                     ),
                io.Float.Input       ("initial_bias",  default=0.0,
                                      min=-0.5, max=0.5, step=0.01, round=0.01,
                                      tooltip="Adjusts the bias of the initial noise; usually left at 0.0. "
                                              "Positive values amplify the dominant features of the prompt "
                                              "(e.g., making bright scenes brighter and dark scenes darker), "
                                              "while negative values dampen them. Note that its effect varies "
                                              "from prompt to prompt; it is not a simple brightness control. ",
                                     ),
                io.Float.Input       ("initial_overdose",  default=0.0,
                                      min=-0.5, max=0.5, step=0.01, round=0.01,
                                      tooltip="Adjusts the amplitude of the initial noise; usually left at 0.0. "
                                              "Positive values amplify the noise, typically producing images with "
                                              "more vivid colors, stronger contrast and more pronounced details, "
                                              "while negative values reduce it, giving smoother, flatter and more "
                                              "uniform results. ",
                                     ),

                zi.Separator.Input("divider1", mode="divider", height=18),#========================

                io.Boolean.Input     ("turbo_creativity",  default=False,
                                      tooltip="Enables turbo creativity. This scrambles the image to boost diversity "
                                              "in compositions while maintaining the general style and tone color. "
                                              "Be aware that this may lead to hallucinations. Use "
                                              "'turbo_creativity_level' to fine-tune how strong the effect becomes. ",
                                     ),
                io.Float.Input       ("turbo_creativity_level",  default=0.8,
                                      min=0.0, max=1.0, step=0.1, round=0.1,
                                      tooltip="Sets the intensity of the turbo creativity effect, from 0.0 to 1.0. "
                                              "At 1.0 the effect is applied at full strength, exactly as intended; "
                                              "at 0.0 it is effectively disabled. Intermediate values produce "
                                              "proportionally milder scrambling, which is useful for adding "
                                              "compositional variety while keeping the model's hallucinations "
                                              "under control. Only takes effect when 'turbo_creativity' is enabled. ",
                                     ),

                zi.Separator.Input("divider2", mode="spacer", height=3),#==========================

                io.Boolean.Input     ("detailed_sampling",  default=False,
                                      tooltip="Enables detailed sampling for the final part of the sampling process. "
                                              "When enabled, the last steps are denoised by an alternative sampler "
                                              "that is slower but produces finer details and sharper textures. "
                                              "Use 'detailed_sampling_level' to control how many steps are handled "
                                              "by this detailed sampler. "
                                     ),
                io.Float.Input       ("detailed_sampling_level",  default=0.2,
                                      min=0.0, max=1.0, step=0.1, round=0.1,
                                      tooltip="Sets the fraction of the total steps that are denoised by the detailed "
                                              "sampler: 0.0 disables it, 1.0 applies it to every step. Higher values "
                                              "produce finer details, but also make the sampling process longer and "
                                              "slower. Only takes effect when 'detailed_sampling' is enabled. "
                                     ),

                zi.Separator.Input("divider3", mode="divider", height=18),#========================

                io.Combo.Input       ("sigma_preset",  default="bravo",
                                      options=["alpha", "bravo"],
                                      tooltip="Selects the predefined sigma (noise-level) schedule applied across "
                                              "the sampling stages. 'bravo' is the recommended default, it is the "
                                              "second revision and produced the best overall results in most cases. "
                                              "'alpha' is the original schedule, kept available because it may still "
                                              "give better results in some specific cases. "
                                     ),
                io.Combo.Input       ("latent_scaling",
                                      options=cls.sampling_scales(),
                                      tooltip="Determines the resolution scale applied to latents during each "
                                              "sampling stage. 'Max Speed' uses lower internal scaling for faster "
                                              "generation, while 'Max Quality' employs higher scaling to preserve "
                                              "finer details and structural integrity at the cost of processing time. "
                                     ),
                io.Combo.Input       ("spectral_tilt",
                                      options=cls.spectral_tilts(),
                                      tooltip="Applies a frequency-based bias to the noise across sampling stages. "
                                              "Early stages amplify low-frequency noise to establish composition, "
                                              "while later stages shift focus to high-frequency components to sharpen "
                                              "fine details. Each preset defines which stages (1, 2, or 3) receive "
                                              "this spectral modification and the intensity of the adjustment. "
                                     ),
            ],
            outputs=[
                io.Latent.Output(display_name="latent_output",
                                 tooltip="The resulting denoised latent image, ready for decoding "
                                         "by a VAE or passed to another node for further processing. "
                                ),
            ]
        )

    #__ FUNCTION __________________________________________
    @classmethod
    def execute(cls,
                latent_input           : dict[str, Any],
                model                  : Any,
                positive               : list,
                seed                   : int,
                steps                  : int,
                initial_bias           : float,
                initial_overdose       : float,
                turbo_creativity       : bool,
                turbo_creativity_level : float,
                detailed_sampling      : bool,
                detailed_sampling_level: float,
                sigma_preset           : str,
                latent_scaling         : str,
                spectral_tilt          : str,
                *,
                positive_stg2 : list | None                = None,
                positive_stg3 : list | None                = None,
                settings      : dict[str,str] | str | None = None,
                denoise       : float                      = 1.0,
                **kwargs
                ) -> io.NodeOutput:

        # if settings were provided as a string, convert them to a dictionary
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

        # set sigma limits when denoise is less than 1.0, typically used for inpainting
        sigma_limits = ( denoise**0.5 , 0 ) if denoise < 0.999 else None


        # turbo_creativity enables stage2 scrambling + coherence step
        stage2_keep_coherence     = False
        stage2_scramble           = False
        stage2_scramble_intensity = 0.0
        if turbo_creativity:
            # when the seed is a multiple of 3, turbo_creativity disables the
            # coherence pre-processing step that keeps coherence; this increases
            # hallucinations but also enhances creativity
            _high_as_a_kite = (seed % 3) == 0
            stage2_keep_coherence     = False if _high_as_a_kite else True
            stage2_scramble           = True
            stage2_scramble_intensity = turbo_creativity_level

        # little hack to determine the influence of stage 2 prompt when there are
        # separate prompts for stages 1 and 2 and "turbo creativity + refined" is enabled:
        #
        #  - If `positive_stg3` is disconnected, it's considered weak stage 2 conditioning,
        #    and the coherence pre-processing for stage 2 uses the prompt from STAGE-1
        #  - If `positive_stg3` is connected, it's considered strong stage 2 conditioning,
        #    and the coherence pre-processing for stage 2 uses the prompt from STAGE-2.
        #
        weak_stg2_prompt_influence = (positive_stg3 is None)

        # define sampler and (sampler_b) for each stage;
        samplers  : list[str|object] = [ "euler"     , "euler"    , "euler"     ]
        samplers_b: list[str|object] = [ "dpmpp_sde" , "dpmpp_sde", "dpmpp_sde" ]

        # when "Spectral Tilt" is enabled, a custom sampler is used (EulerAss or DPMPP_SDEss),
        # depending on which stage ("1", "2" or "3") is active
        stilt_stages, alpha_tilting, spectral_tilt_sharpness = _SPECTRAL_TILTS_BY_NAME[spectral_tilt]
        if "1" in stilt_stages:
            samplers[0]   = EulerAss   (alpha_tilting, alpha_sharpness=spectral_tilt_sharpness)
            samplers_b[0] = DPMPP_SDEss(alpha_tilting, alpha_sharpness=spectral_tilt_sharpness)
        if "2" in stilt_stages:
            samplers[1]   = EulerAss   (alpha_tilting, alpha_sharpness=spectral_tilt_sharpness)
            samplers_b[1] = DPMPP_SDEss(alpha_tilting, alpha_sharpness=spectral_tilt_sharpness)
        if "3" in stilt_stages:
            samplers[2]   = EulerAss   (alpha_tilting, alpha_sharpness=spectral_tilt_sharpness)
            samplers_b[2] = DPMPP_SDEss(alpha_tilting, alpha_sharpness=spectral_tilt_sharpness)

        # resolve the latent size scale for each stage:
        #  scales[0] -> scale used during the initial (and optional) noise estimation
        #  scales[1] -> scale used during the first stage
        #  scales[2] -> scale used during the second stage
        latent_sample_scales = _SAMPLING_SCALES_BY_NAME.get(latent_scaling)

        # remap "initial_bias" into the internal `initial_noise_bias_level` value.
        # the three-point range (negative / neutral / positive) is read from `settings`;
        # if the user did not supply the range, fall back to _INITIAL_BIAS_RANGE
        value_range = _read_tuple_from_settings("initial_bias", settings, length=3, default=_INITIAL_BIAS_RANGE )
        initial_noise_bias_level = _bipolar_lerp(round(initial_bias, 2)*2, value_range[0], value_range[1], value_range[2])

        # remap "initial_overdose" into the internal `initial_noise_overdose` value.
        # the three-point range (negative / neutral / positive) is read from `settings`;
        # if the user did not supply the range, fall back to _INITIAL_OVERDOSE_RANGE
        value_range = _read_tuple_from_settings("initial_overdose", settings, length=3, default=_INITIAL_OVERDOSE_RANGE )
        initial_noise_overdose = _bipolar_lerp(round(initial_overdose, 2)*2, value_range[0], value_range[1], value_range[2])


        # run the Z-Sampler Turbo core method on the latent image
        latent_output = zsampler_turbo_core(
            latent_input,
            model,
            positive,
            seed  = seed,
            steps = steps,
            initial_noise_bias_level = initial_noise_bias_level,
            initial_noise_overdose   = initial_noise_overdose,
            latent_sample_scales     = latent_sample_scales,
            sigma_preset_name        = sigma_preset,
            sigma_limits             = sigma_limits,
            positive_stg2_preproc    = positive if weak_stg2_prompt_influence else positive_stg2,
            positive_stg2            = positive_stg2,
            positive_stg3            = positive_stg3,
            stage2_scramble          = stage2_scramble,
            stage2_scramble_intensity= stage2_scramble_intensity,
            stage2_preproc_steps     = 1 if stage2_keep_coherence else 0,
            samplers                 = (*samplers,),
            samplers_b               = (*samplers_b,),
            samplers_b_start_step    = int( steps * (1.0 - detailed_sampling_level) ),
            progress_preview = ProgressPreview.from_model(model),
        )

        return io.NodeOutput(latent_output)


    #__ internal functions ________________________________

    @staticmethod
    def spectral_tilts() -> list[str]:
        return list( _SPECTRAL_TILTS_BY_NAME.keys() )

    @staticmethod
    def sampling_scales() -> list[str]:
        return list( _SAMPLING_SCALES_BY_NAME.keys() )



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

    The value stored under `varname` is expected to be a string containing comma-separated
    numbers, optionally wrapped in parentheses (e.g., "(-1.0, 0.0, 1.0)"). The string must
    contain at least `length` numbers; any extra numbers are ignored.

    The function falls back to `default` whenever the input cannot be used, that is:
    when the key is missing, when there are fewer than `length` numbers, when any
    number cannot be parsed as a float, or when any number is not finite (NaN or Inf).

    Args:
        varname  : The key to look up in the settings dictionary.
        settings : A dictionary of string key-value pairs, or None.
        length   : The number of elements to read (and return). Must be non-negative.
        default  : The fallback tuple returned when the value is missing or invalid.
                   It must contain exactly the number of elements given by `length`.
    Returns:
        A tuple of exactly `length` finite floats, or `default` if the value is missing or invalid.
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
