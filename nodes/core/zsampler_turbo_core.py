"""
File    : zsampler_turbo_core.py
Purpose : The core method for the "Z-Sampler Turbo" process.
Author  : Martin Rizzo | <martinrizzo@gmail.com>
Date    : Mar 16, 2026
Repo    : https://github.com/martin-rizzo/ComfyUI-ZImagePowerNodes
License : MIT
- - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
                          ComfyUI-ZImagePowerNodes
         ComfyUI nodes designed specifically for the "Z-Image" model.
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
"""
import torch
import torch.nn.functional as F
import comfy.utils
import comfy.sample
import comfy.samplers
import comfy.sampler_helpers
from comfy.samplers import KSAMPLER
from typing         import Final, Any, TypeAlias, cast
from .progress_bar  import ProgressPreview
from .system        import debug_print
from .zsampler_turbo_corehelp import sampler_from_name, \
                                     generate_noise, \
                                     inject_freq_noise, \
                                     truncate_sigmas_by_step_range, \
                                     truncate_sigmas_by_value_range, \
                                     refine_sigma_sequence, \
                                     merge_sigmas, \
                                     accumulate_edge_fragments, \
                                     get_latent_size, \
                                     adjust_latent_size
ComfyLatent      : TypeAlias = dict[str, Any]
ComfyModel       : TypeAlias = Any
ComfyConditioning: TypeAlias = list[ tuple[torch.Tensor,dict] ]
_DEFAULT_INJECT_NOISE_FREQS     = (  0,   0,   0)
_DEFAULT_INJECT_NOISE_SCALES    = (0.0, 0.0, 0.0)
_SCRAMBLE_COUNTS_DISABLED       = ( 0,  0,  0,  0)
_SCRAMBLE_COUNTS_DEFAULT        = ( 1,  0,  1,  0)
_SCRAMBLE_COUNTS_EVEN_SEED      = ( 2, -1,  2, -1)
_SCRAMBLE_COUNTS_MULTIPLE_OF_10 = (-2, -2, -2, -2)

_HEIGHT_WIDTH_DIMS: Final[tuple[int, int]] = (2, 3)
"""The Height x Width dimensions within the latent tensor (B, C, H, W)"""


def zsampler_turbo_core(latent_input             : ComfyLatent,
                        model                    : ComfyModel,
                        positive                 : ComfyConditioning,
                        *,
                        seed                     : int,
                        steps                    : int,
                        initial_noise_bias_level : float                                   = 0.0,
                        initial_noise_overdose   : float                                   = 0.0,
                        noise_est_sample_size    : str | int | None                        = None,
                        latent_sample_scales     : tuple[float,float,float] | None         = None,
                        sigma_preset_name        : str | None                              = None,
                        sigma_offsets            : list[float] | None                      = None,
                        sigma_limits             : tuple[float,float] | list[float] | None = None,
                        sigma_step_range         : tuple[int,int] | list[int] | None       = None,
                        start_with_noise         : bool                                    = True,
                        end_with_denoise         : bool                                    = True,
                        positive_stg2_preproc    : ComfyConditioning | None                = None,
                        positive_stg2            : ComfyConditioning | None                = None,
                        positive_stg3            : ComfyConditioning | None                = None,
                        stage2_scramble          : bool                                    = False,
                        stage2_scramble_intensity: float                                   = 1.0,
                        stage2_scramble_counts   : tuple[int,int,int,int] | None           = None,
                        stage2_preproc_steps     : int                                     = 0,
                        extra_noise_freqs        : tuple[int  ,...] | None                 = None,
                        extra_noise_scales       : tuple[float,...] | None                 = None,
                        samplers                 : tuple[str|object, ...] | None           = None,
                        samplers_b               : tuple[str|object, ...] | None           = None,
                        samplers_b_start_step    : int                                     = 9999,
                        progress_preview         : ProgressPreview
                        ) -> dict[str, Any]:
    """
    Perform a three-stage denoising process on a latent input.

    Args:
        latent_input             : ComfyUI LATENT dictionary containing the initial latent tensor to be denoised.
                                    Includes keys such as "samples", and optional "noise_mask" or "batch_index".
                                    The "samples" element should be a tensor of shape (B, C, H, W).
        model                    : The ComfyUI MODEL object used for the denoising process.
        positive                 : Positive conditioning applied during denoising.
        seed                     : Seed for the deterministic random number generator used throughout sampling.
        steps                    : Total number of denoising steps; used internally to calculate sigma values.
        initial_noise_bias_level : The proportion of the estimated noise bias to apply before the first step.
                                    0.0 = no bias applied; 1.0 = 100% of the estimated noise bias applied.
        initial_noise_overdose   : The level of over-amplitude in the initial noise scale.
                                    0.0 = default scale; positive values increase scale (e.g., 0.1 = 10% increase);
                                    negative values decrease scale (e.g., -0.1 = 10% decrease).
        noise_est_sample_size    : DEPRECATED: use `latent_sample_scales[0]` instead.
                                    The size in pixels for initial noise estimation.
                                    Accepts string input (e.g., "512px"). If `None`, the size is derived from
                                    `latent_sample_scales[0]`.
        latent_sample_scales     : A tuple of scale factors for the latent sample across stages:
                                     - [0] = scale for initial/optional noise estimation. (replaces `noise_est_sample_size`)
                                     - [1] = scale for the first stage.
                                     - [2] = scale for the second stage.
        sigma_preset_name        : Name of a predefined sigma schedule (e.g. "alpha", "bravo").
                                    Defaults to `None` (which uses the "alpha" preset).
        sigma_offsets            : Optional list of offsets to apply to the calculated sigma values.
        sigma_limits             : Optional tuple defining the minimum and maximum limits for sigma values.
                                    When the upper limit is below 1.0 (equivalent to a "denoising strength"
                                    below 1.0 in ComfyUI), the process is treated as inpainting: stages 1 and 2
                                    are merged into a single stage, and all stage-2 "creativity" features
                                    (scramble, preproc) are silently disabled.
        sigma_step_range         : Optional tuple with the range of steps that will actually be performed.
        start_with_noise         : If `True` (default), injects noise at the start. Set to `False` to preserve
                                    existing noise from previous processes.
        end_with_denoise         : If `True` (default), zeros out residual noise at the end. Set to `False` to
                                    maintain noise for subsequent processes.
        positive_stg2_preproc    : Optional positive conditioning for stage two preprocessing.
                                    Defaults to `None` (uses main positive conditioning).
        positive_stg2            : Optional positive conditioning for stage two.
                                    Defaults to `None` (uses main positive conditioning).
        positive_stg3            : Optional positive conditioning for stage three.
                                    Defaults to `None` (uses stage two conditioning).
        stage2_scramble          : If `True`, enables latent image scrambling at the start of stage two to
                                    increase compositional variety without altering style.
        stage2_scramble_intensity: How strongly the scrambling is applied at the start of stage two.
                                    Ranges from 0.0 to 1.0, where 0.0 disables the scrambling entirely and 1.0
                                    fully replaces the latent with its scrambled version; values in between blend
                                    the scrambled latent with the original one. Defaults to 1.0.
        stage2_scramble_counts   : Optional tuple of four signed integers (left, top, right, bottom) that determine
                                    the amount of steps for the latent scrambling. Zero values mean "skip that side",
                                    positive values add normal fragments from that side, while negative values add
                                    randomly flipped fragments.
                                    If this parameter is (0,0,0,0), no scrambling is performed even if `stage2_scramble=True`.
                                    If this parameter is None (default), the amount of steps is pseudo-randomly
                                    determined when `stage2_scramble=True`.
        stage2_preproc_steps     : Number of preprocessing steps in stage two to improve coherence and reduce
                                    hallucinations. Defaults to 0.
        extra_noise_freqs        : Optional frequencies at which additional noise is injected into the latent image
                                    during each stage. The first two values correspond to stage1 and stage2, while all
                                    following values correspond to stage3. If `None` (default), no extra noise is injected.
                                    These frequencies determine the granularity of noise injection.
                                    For example, a value of 1024 means noise is injected into every pixel, while a
                                    value of 512 means noise is injected every second pixel, with intermediate pixels
                                    being interpolated. Lower frequency values result in smoother noise transitions
                                    across the image.
        extra_noise_scales       : Optional scales for extra noise injected into the latent image in each stage.
                                    The first two values correspond to stage1 and stage2, while all following
                                    values correspond to stage3. If `None` (default), no extra noise is injected.
        samplers                 : Optional tuple of sampler names (or KSAMPLER objects), one per stage
                                    (stage 1, stage 2 and stage 3); any stage missing from the tuple falls
                                    back to the "euler" sampler.
                                    Defaults to `None`, which uses "euler" for all stages.
        samplers_b               : Optional tuple of sampler names (or KSAMPLER objects), one per stage, used as
                                    alternative samplers for the final part of the diffusion process, from the step
                                    given by `samplers_b_start_step` onwards.
                                    Defaults to `None`, which means no alternative sampler is used.
        samplers_b_start_step    : The step index at which `samplers_b` takes over from the main samplers; every step
                                    after this index is denoised with `samplers_b`.
                                    Defaults to 9999 (effectively disabling the alternative sampler).
        progress_preview         : A `ProgressPreview` object to track and display sampling progress.

    Returns:
        A ComfyUI LATENT dictionary containing the denoised output.
    """
    # z-image turbo is a cfg-distilled model requiring CFG=1.0, which discard
    # negative conditioning, here we set it to `positive` for simplicity
    negative = positive

    if latent_sample_scales is None:
        latent_sample_scales = (1.0, 1.0, 1.0)

    # convert sampler names to sampler objects,
    sampler_objs   : tuple[KSAMPLER, ...] | None = None
    sampler_objs_b : tuple[KSAMPLER, ...] | None = None
    if isinstance(samplers, (tuple,list)):
        sampler_objs   = tuple( sampler_from_name(s) if isinstance(s,str) else cast(KSAMPLER,s) for s in samplers )
    if isinstance(samplers_b, (tuple,list)):
        sampler_objs_b = tuple( sampler_from_name(s) if isinstance(s,str) else cast(KSAMPLER,s) for s in samplers_b )

    #if sampler_objs is not None and len(sampler_objs) < 3:
    #    logger.warning("")
    #if sampler_objs_b is not None and len(sampler_objs_b) < 3:
    #    logger.warning("")

    # validate `extra_noise_freqs/scales`
    if extra_noise_freqs is not None:
        if not isinstance(extra_noise_freqs,tuple) or len(extra_noise_freqs) < 3:
            raise ValueError("`inject_noise_freqs` must be None or a tuple of at least 3 ints.")
    if extra_noise_scales is not None:
        if not isinstance(extra_noise_scales,tuple) or len(extra_noise_scales) < 3:
            raise ValueError("`inject_noise_scales` must be None or a tuple of at least 3 floats")

    # validate `stage2_scramble_counts`
    if stage2_scramble_counts is not None:
        if not isinstance(stage2_scramble_counts,tuple) or len(stage2_scramble_counts) != 4:
            raise ValueError("`stage2_scramble_counts` must be None or a tuple of 4 integers")

    # validate sigma_limits & sigma_step_range
    if sigma_limits is not None:
        if not isinstance(sigma_limits, (tuple,list)) or len(sigma_limits)<2:
            raise ValueError("sigma_limits must be a tuple or list with at least two float values")
    if sigma_step_range is not None:
        if not isinstance(sigma_step_range, (tuple,list)) or len(sigma_step_range)<2:
            raise ValueError("sigma_step_range must be a tuple or list with at least two integer values")

    # force `inject_noise_freqs/scales` to be tuples of 3 elements
    if extra_noise_freqs is None:
        extra_noise_freqs  = _DEFAULT_INJECT_NOISE_FREQS
    if extra_noise_scales is None:
        extra_noise_scales = _DEFAULT_INJECT_NOISE_SCALES

    # force `stage2_scramble_counts` to be a tuple of 4 integers
    if not stage2_scramble:
        stage2_scramble_counts = _SCRAMBLE_COUNTS_DISABLED
    elif stage2_scramble_counts is None:
        stage2_scramble_counts = _SCRAMBLE_COUNTS_MULTIPLE_OF_10 if (seed % 10) == 0 else \
                                 _SCRAMBLE_COUNTS_EVEN_SEED      if (seed %  2) == 0 else \
                                 _SCRAMBLE_COUNTS_DEFAULT


    # get the sigmas for the 3 stages from the preset name ("alpha" or "bravo")
    sigma_preset = SIGMA_PRESETS_BY_NAME.get(sigma_preset_name) if sigma_preset_name else None
    if not sigma_preset:
        sigma_preset = SIGMA_PRESETS_BY_NAME["alpha"]
    if len(sigma_preset) != 7:
        raise ValueError(f"Sigma presets must have 7 elements but the \"{sigma_preset_name}\" preset has {len(sigma_preset)} elements")
    index   = min(max( 3, steps), 9 ) - 3
    sigmas1 = list(sigma_preset[index][0]) if sigma_preset[index][0] else None
    sigmas2 = list(sigma_preset[index][1]) if sigma_preset[index][1] else None
    sigmas3 = list(sigma_preset[index][2]) if sigma_preset[index][2] else None

    # when the number of steps is greater than 9, the same 9-step sigma
    # sequence is used, but the Stage 2 and Stage 3 are refined to match
    # the required number of steps
    if steps>9:
        additional_steps = (steps-9)
        n1 = int( 0.4 + 0.6 * additional_steps )
        n2 = additional_steps - n1
        sigmas2 = refine_sigma_sequence(sigmas2, n1)
        sigmas3 = refine_sigma_sequence(sigmas3, n2)

    # add the values of sigmas_offset to each sigma in the 3 lists
    if sigma_offsets:
        offset_iter = iter(sigma_offsets)
        if isinstance(sigmas1, list):
            for i in range( len(sigmas1) ):
                sigmas1[i] += next(offset_iter, 0.0)
        if isinstance(sigmas2, list):
            for i in range(len(sigmas2) - 1):
                sigmas2[i] += next(offset_iter, 0.0)
        if isinstance(sigmas3, list):
            for i in range(len(sigmas3) - 1):
                sigmas3[i] += next(offset_iter, 0.0)

    # NOTE: the following code may soon be deprecated as 'noise_est_sample_size'
    # is being replaced by 'latent_sample_scales[0]':
    #   sample_size is noise_est_sample_size converted to (width, height) tuple
    #   or None if "full_size" option was selected
    sample_size : tuple[int,int] | None = None
    if isinstance(noise_est_sample_size, str) and noise_est_sample_size.endswith("px"):
        value = int(noise_est_sample_size[:-2])
        sample_size = int(value//8), int(value//8)
    elif isinstance(noise_est_sample_size, (int,float)):
        value = int(noise_est_sample_size)
        sample_size = int(value//8), int(value//8)

    # execute the 3-stage denoising process
    return execute_3_stage_denoising(latent_input, model, positive, negative,
                                     seed                     = seed,
                                     cfg                      = 1.0,
                                     samplers                 = sampler_objs,
                                     samplers_b               = sampler_objs_b,
                                     samplers_b_start         = samplers_b_start_step,
                                     sigmas1                  = sigmas1,
                                     sigmas2                  = sigmas2,
                                     sigmas3                  = sigmas3,
                                     sigma_limits             = sigma_limits,
                                     sigma_step_range         = sigma_step_range,
                                     start_with_noise         = start_with_noise,
                                     end_with_denoise         = end_with_denoise,
                                     positive_stg2_preproc    = positive_stg2_preproc,
                                     positive_stg2            = positive_stg2,
                                     positive_stg3            = positive_stg3,
                                     initial_noise_bias_level = initial_noise_bias_level,
                                     initial_noise_overdose   = initial_noise_overdose,
                                     noise_est_sample_size    = sample_size,
                                     latent_sample_scales     = latent_sample_scales,
                                     extra_noise_scales       = extra_noise_scales,
                                     extra_noise_freqs        = extra_noise_freqs,
                                     stage2_scramble_counts   = stage2_scramble_counts,
                                     stage2_scramble_intensity= stage2_scramble_intensity,
                                     stage2_preproc_steps     = stage2_preproc_steps,
                                     progress_preview = progress_preview,
                                     )


def execute_3_stage_denoising(comfy_latent: ComfyLatent,
                              model       : ComfyModel,
                              positive    : ComfyConditioning,
                              negative    : ComfyConditioning,
                              *,
                              seed                     : int,
                              cfg                      : float,
                              samplers                 : tuple[KSAMPLER, ...] | None,
                              samplers_b               : tuple[KSAMPLER, ...] | None,
                              samplers_b_start         : int,
                              sigmas1                  : torch.Tensor | list | tuple | None,
                              sigmas2                  : torch.Tensor | list | tuple | None,
                              sigmas3                  : torch.Tensor | list | tuple | None,
                              sigma_limits             : tuple[float,float] | list[float] | None = None,
                              sigma_step_range         : tuple[int,int]     | list[int]   | None = None,
                              start_with_noise         : bool                                    = True,
                              end_with_denoise         : bool                                    = True,
                              positive_stg2_preproc    : ComfyConditioning | None                = None,
                              positive_stg2            : ComfyConditioning | None                = None,
                              positive_stg3            : ComfyConditioning | None                = None,
                              initial_noise_bias_level : float                                   = 0.0,
                              initial_noise_overdose   : float                                   = 0.0,
                              noise_est_sample_size    : tuple[int,int] | None                   = None,
                              latent_sample_scales     : tuple[float,float,float]                = ( 1.0, 1.0, 1.0),
                              extra_noise_freqs        : tuple[int  ,...]                        = (  0,   0,   0),
                              extra_noise_scales       : tuple[float,...]                        = (0.0, 0.0, 0.0),
                              stage2_scramble_counts   : tuple[int,int,int,int]                  = (0,0,0,0),
                              stage2_scramble_intensity: float                                   = 1.0,
                              stage2_preproc_steps     : int                                     = 0,
                              progress_preview         : ProgressPreview,
                              ):
    """
    Executes a three-stage denoising process on the provided latent image.

    The process is divided into three consecutive stages:
      - Stage 1 works as a standard denoising process, always using the fixed `sigmas1` sequence.
      - Stage 2 continues the denoising from a jump-back sigma sequence (`sigmas2`); at the
        beginning of this stage is where the "creativity" features (latent scrambling and
        coherence pre-processing) are applied.
      - Stage 3 is a refining stage (`sigmas3`) that goes back to a higher sigma, re-adds noise and
        denoises again to improve the final details.

    Args:
        comfy_latent             : ComfyUI LATENT dict containing the initial latent tensor to be denoised.
                                    Includes keys like "samples" and optional "noise_mask", "batch_index".
        model                    : ComfyUI MODEL obj representing the model to use for denoising.
        positive                 : Positive prompt/conditioning applied to the model during denoising.
        negative                 : Negative prompt/conditioning applied to the model during denoising.
                                    NOTE: z-image turbo is a cfg-distilled model that requires CFG=1.0, so the
                                    caller passes the `positive` conditioning here for simplicity.
        seed                     : Seed for the deterministic RNG used throughout the denoising process.
                                    Each stage derives its own noise seed from this value, because giving
                                    every stage its own seed helps improve the final quality.
        cfg                      : Classifier-free guidance scale that controls the influence of negative prompts.
                                    A value of 1.0 means the negative prompt has no effect on generation.
        samplers                 : Optional tuple of `KSAMPLER` objects, one per stage (stage 1, stage 2 and stage 3);
                                    any stage missing from the tuple falls back to the "euler" sampler.
                                    `None` = use the "euler" sampler for all three stages.
        samplers_b               : Optional tuple of `KSAMPLER` objects, one per stage, used as alternative samplers
                                    for the final part of the diffusion process, from the step given by
                                    `samplers_b_start` onwards. Any stage missing from the tuple keeps using the
                                    main sampler for that stage. `None` = no alternative sampler is used.
        samplers_b_start         : The step index at which `samplers_b` takes over from the main samplers; every step
                                    after this index is denoised with `samplers_b`. It is safe to use values outside
                                    the range of the total number of steps: for example, 9999 disables the alternative
                                    samplers entirely.
        sigmas1                  : Sigma values for the first stage of denoising. Can be a tensor, list, or None.
                                    If `None`, the first stage is skipped.
        sigmas2                  : Sigma values for the second stage of denoising. Can be a tensor, list, or None.
                                    If `None`, the second stage is skipped.
        sigmas3                  : Sigma values for the third stage of denoising. Can be a tensor, list, or None.
                                    If `None`, the third stage is skipped.
        sigma_limits             : The range of sigma values where the denoising process should be performed.
                                    Steps with sigmas outside this range will be ignored.
                                    Can be a tuple or list of two floats, or None if all steps should be processed.
                                    When the upper limit is below 1.0 (equivalent to a "denoising strength" below
                                    1.0 in ComfyUI), the process is treated as inpainting: stages 1 and 2 are
                                    merged into a single stage and all stage-2 "creativity" features
                                    (scramble, preproc) are silently disabled.
        sigma_step_range         : The range of steps to be processed, as [start_step, end_step).
                                    Steps outside this range will be ignored.
                                    Can be a tuple or list of two integers, or None if all steps should be processed.
        start_with_noise         : If `True` (default), begins the denoising process by injecting noise.
                                    Set to `False` to preserve noise from a previous process (chaining samplers).
        end_with_denoise         : If `True` (default), ends the denoising process by zeroing out residual noise.
                                    Set to `False` to preserve noise for a next process (chaining samplers).
        positive_stg2_preproc    : Optional positive conditioning to be used in the second stage pre-processing.
                                    If `None` (default), the main positive conditioning will be used.
        positive_stg2            : Optional positive conditioning to be used in the second stage.
                                    If `None` (default), the main positive conditioning will be used.
        positive_stg3            : Optional positive conditioning to be used in the third stage.
                                    If `None` (default), the second stage positive conditioning will be used.
        initial_noise_bias_level : The proportion of the estimated noise bias to apply before the first denoising step.
                                    0.0 = no noise bias applied
                                    1.0 = using 100% of the estimated noise bias
                                    The bias is estimated only when the first stage starts from the beginning of
                                    the sigma table and this value is different from zero.
        initial_noise_overdose   : The level of over-amplitude in the initial noise scale.
                                    0.0 = default noise amplitud scale;
                                    positive values will increase the noise scale, e.g: 0.1 = 10% increment;
                                    negative values will reduce the noise scale, e.g: -0.1 = 10% decrement.
        noise_est_sample_size    : The size of the latent for initial noise estimation.
                                    Must be a tuple (width, height) or None.
                                    If `None`, the size of the latent input will be used.
        latent_sample_scales     : A tuple of three scale factors used to resize the latent at each stage:
                                    - [0] = scale for the initial/optional noise estimation.
                                    - [1] = scale for the first stage.
                                    - [2] = scale for the second stage.
                                    The third stage always uses the original latent size.
                                    If the scale of stage 1 differs from the scale of stage 2, a full denoise is
                                    forced between both stages.
        extra_noise_freqs        : Optional frequencies at which additional noise is injected into the latent image
                                    during each stage. The first two values correspond to stage1 and stage2, while all
                                    following values correspond to stage3.
                                    These frequencies determine the granularity of noise injection.
                                    For example, a value of 1024 means noise is injected into every pixel, while a
                                    value of 512 means noise is injected every second pixel, with intermediate pixels
                                    being interpolated. Lower frequency values result in smoother noise transitions
                                    across the image.
        extra_noise_scales       : Optional scales for extra noise injected into the latent image in each stage.
                                    The first two values correspond to stage1 and stage2, while all following
                                    values correspond to stage3.
        stage2_scramble_counts   : Optional tuple of four signed integers (left, top, right, bottom) that determine
                                    the amount of steps for the latent scrambling. Zero values mean "skip that side",
                                    positive values add normal fragments from that side, while negative values add
                                    randomly flipped fragments.
                                    If this parameter is (0,0,0,0) (default), no scrambling is performed.
        stage2_scramble_intensity: How strongly the scrambling is applied at the start of stage two.
                                    Ranges from 0.0 to 1.0, where 0.0 disables the scrambling entirely and 1.0
                                    fully replaces the latent with its scrambled version; values in between blend
                                    the scrambled latent with the original one. Defaults to 1.0.
        stage2_preproc_steps     : Optional number of steps to be performed as preprocessing in the second stage.
                                    This can improve coherence and reduce hallucinations.
                                    If zero (default), no preprocessing is performed.
        progress_preview         : A `ProgressPreview` object for displaying progress during the denoising process.

    Returns:
        A dictionary with the updated latent image data after all three denoising stages.

    Notes:
        - Stages 1 and 2 normally operate as a single continuous denoising process; however, a full denoise is
          forced between them whenever any "creativity" feature is enabled (scramble or pre-processing) or when
          the latent size of stage 1 differs from the latent size of stage 2, since those processes must be
          applied to a noise-free latent.
        - When the maximum value of `sigma_limits` is below 1.0, the process is considered inpainting and the
          stages 1 and 2 are merged, disabling all stage-2 "creativity" features.
        - Each stage resizes the latent to the size defined by `latent_sample_scales` before denoising it.
        - Stage 1 uses `seed` as noise seed, stage 2 uses `seed+16`, and stage 3 always uses a fixed noise seed
          (696969) with a noise scale of 1.0.
    """
    SIGMA_START     = 1.0
    DEFAULT_SAMPLER = samplers[0] if samplers is not None else sampler_from_name("euler")

    # calculate the latent size for each stage
    stage3_latent_size = get_latent_size(comfy_latent) or (1024, 1024)
    stage2_latent_size = _calc_sample_size(stage3_latent_size, scale=latent_sample_scales[2])
    stage1_latent_size = _calc_sample_size(stage3_latent_size, scale=latent_sample_scales[1])
    stage0_latent_size = _calc_sample_size(stage3_latent_size, scale=latent_sample_scales[0])

    # force all conditioning to be valid
    #  - if positive cond for stage-2-preprocessing is not provided, it will be the same as main conditioning
    #  - if positive cond for stage-2 is not provided, it will be the same as main conditioning
    #  - if positive cond for stage-3 is not provided, it will be the same as the stage-2
    positive_stg2_preproc = _valid_conditioning(positive_stg2_preproc, default=positive)
    positive_stg2         = _valid_conditioning(positive_stg2        , default=positive)
    positive_stg3         = _valid_conditioning(positive_stg3        , default=positive_stg2)

    # force each `sigma` to be a tensor
    if isinstance(sigmas1, (list,tuple)):
        sigmas1 = torch.tensor(sigmas1, device='cpu')
    if isinstance(sigmas2, (list,tuple)):
        sigmas2 = torch.tensor(sigmas2, device='cpu')
    if isinstance(sigmas3, (list,tuple)):
        sigmas3 = torch.tensor(sigmas3, device='cpu')

    # enable scrambling and coherence pre-processing only when non-empty counts are provided
    is_stg2_scramble_enabled = any(stage2_scramble_counts) and stage2_scramble_intensity > 0.0
    is_stg2_preproc_enabled  = stage2_preproc_steps > 0

    # typically, stage1 and stage2 should operate as a single continuous
    # denoising process; however, a full denoise is required between these
    # stages if any "creativity" feature is enabled, as these processes must
    # be applied to a noise-free latent
    force_denoise_stg1_stg2 = is_stg2_scramble_enabled or is_stg2_preproc_enabled or stage1_latent_size != stage2_latent_size

    # store the stage1 & stage3 sigmas to later evaluate if it was truncated
    original_sigmas1 = sigmas1
    original_sigmas3 = sigmas3

    # calcular el step al cual comienza cada stage.
    # Ej: `stage2_base_step` es el numero de step within the complete schedule donde comienza la stage2
    stage1_base_step = 0
    stage2_base_step = stage1_base_step + _num_steps(sigmas1)
    stage3_base_step = stage2_base_step + _num_steps(sigmas2)

    # truncate the sigmas to the specified range of steps. [start_step, end_step)
    if isinstance(sigma_step_range, (list,tuple)):
        sigmas1 = truncate_sigmas_by_step_range(sigmas1, sigma_step_range, base_step=stage1_base_step)
        sigmas2 = truncate_sigmas_by_step_range(sigmas2, sigma_step_range, base_step=stage2_base_step)
        sigmas3 = truncate_sigmas_by_step_range(sigmas3, sigma_step_range, base_step=stage3_base_step)

    # truncate the sigmas to the specified range of values. [lower_value, upper_value]
    if isinstance(sigma_limits, (list,tuple)):
        sigmas1 = truncate_sigmas_by_value_range(sigmas1, sigma_limits)
        sigmas2 = truncate_sigmas_by_value_range(sigmas2, sigma_limits)
        sigmas3 = truncate_sigmas_by_value_range(sigmas3, sigma_limits)

    # after truncation,
    # check if stage1 and stage3 still start from the beginning of the sigma table
    stage1_starts_from_beginning = False
    if (sigmas1 is not None) and (original_sigmas1 is not None) and sigmas1[0] == original_sigmas1[0]:
        stage1_starts_from_beginning = True

    stage3_start_from_beginning = False
    if (sigmas3 is not None) and (original_sigmas3 is not None) and sigmas3[0] == original_sigmas3[0]:
        stage3_start_from_beginning = True


    # verify if inpainting is being performed by checking if the maximum value
    # in `sigma_limits` is less than 1.0
    # if inpainting is detected, combine stage1 and stage2 into stage1.
    # this action eliminates all stage2 processes including turbo creativity
    if isinstance(sigma_limits, (list,tuple)) and max(sigma_limits[0],sigma_limits[1]) < 1.0:
        sigmas1 = merge_sigmas(sigmas1, sigmas2)
        sigmas2 = None

    # calculate the progress level for each step
    prog1 = 0
    prog2 = prog1 + _num_steps(sigmas1)
    prog3 = prog2 + _num_steps(sigmas2)
    total = prog3 + _num_steps(sigmas3)



    #-- ESTIMATE THE INITIAL NOISE -----------------------

    initial_noise_scale = 1.0
    initial_noise_bias  = 0.0

    # the initial noise scale is directly controlled by the user through the
    # `initial_noise_overdose` parameter; adding extra noise at the beginning
    # generally helps generate images with more vivid colors or pronounced contrasts.
    initial_noise_scale += initial_noise_overdose

    # estimate the initial noise bias, which represents a shift in the mean noise values;
    # since any sigma sequence in this sampler starts with values below 1.0, using this
    # modified initial noise bias can introduce low-frequency components necessary for
    # the denoising process to be effective.
    # this calculation is performed only if the generation starts from pure noise and the
    # user has specified a non-zero level for the initial noise bias.
    if stage1_starts_from_beginning and (initial_noise_bias_level != 0):
        if sigmas1 is not None:

            # agrega un step al calculo de progreso por la estimacion del initial noise
            prog1 += 1 ; prog2 += 1 ; prog3 += 1 ; total += 1

            # estimar el initial noise
            bias, scale = estimate_initial_noise_features(
                            comfy_latent, model, positive, negative,
                            seed         = seed,
                            sampler      = samplers[0] if samplers and len(samplers)>0 else DEFAULT_SAMPLER,
                            sigmas       = [SIGMA_START, sigmas1[0]],
                            sample_size  = noise_est_sample_size or stage0_latent_size,
                            sample_bias  = 0.0,
                            sample_scale = 1.0,
                            progress_preview = ProgressPreview( 100,
                                parent=(progress_preview, 0, 100*prog1/total)),
                            )
            initial_noise_bias = (bias / scale).clamp(-0.005, 0.005)
            initial_noise_bias *= initial_noise_bias_level



    #-- THREE-STAGE PROCESS -------------------------------
    if sigmas1 is not None:
        is_first_stage = True
        is_last_stage  = (sigmas2 is None and sigmas3 is None)
        comfy_latent = adjust_latent_size(comfy_latent, stage1_latent_size)
        comfy_latent = _stage1_core(comfy_latent, model, positive, negative,
                        cfg                 = cfg,
                        sigmas              = sigmas1,
                        sampler             = samplers[0]   if samplers   and len(samplers)>0   else DEFAULT_SAMPLER,
                        sampler_b           = samplers_b[1] if samplers_b and len(samplers_b)>0 else None,
                        sampler_b_start     = samplers_b_start,
                        base_step           = stage1_base_step,
                        add_noise           = (is_first_stage and start_with_noise),
                        force_final_denoise = (is_last_stage  and end_with_denoise) or force_denoise_stg1_stg2,
                        noise_seed          = seed,
                        noise_scale         = initial_noise_scale,
                        noise_bias          = initial_noise_bias,
                        extra_noise_freqs   = extra_noise_freqs [0],
                        extra_noise_scales  = extra_noise_scales[0],
                        progress_preview = ProgressPreview( 100,
                            parent=(progress_preview, 100*prog1/total, 100*prog2/total)),
                        )

    if sigmas2 is not None:
        is_first_stage = (sigmas1 is None)
        is_last_stage  = (sigmas3 is None)
        comfy_latent = adjust_latent_size(comfy_latent, stage2_latent_size)
        comfy_latent = _stage2_core(comfy_latent, model, positive_stg2, negative,
                        cfg                 = cfg,
                        sigmas              = sigmas2,
                        sampler             = samplers[1]   if samplers   and len(samplers)>1   else DEFAULT_SAMPLER,
                        sampler_b           = samplers_b[1] if samplers_b and len(samplers_b)>1 else None,
                        sampler_b_start     = samplers_b_start,
                        base_step           = stage2_base_step,
                        add_noise           = (is_first_stage and start_with_noise) or force_denoise_stg1_stg2,
                        force_final_denoise = (is_last_stage  and end_with_denoise),
                        noise_seed          = seed+16,
                        noise_scale         = initial_noise_scale,
                        noise_bias          = initial_noise_bias,
                        extra_noise_freqs   = extra_noise_freqs [1],
                        extra_noise_scales  = extra_noise_scales[1],
                        scramble_counts     = stage2_scramble_counts    if is_stg2_scramble_enabled else (0,0,0,0),
                        scramble_intensity  = stage2_scramble_intensity if is_stg2_scramble_enabled else 0.0,
                        preproc_steps       = stage2_preproc_steps if is_stg2_preproc_enabled else 0,
                        preproc_positive    = positive_stg2_preproc,
                        progress_preview = ProgressPreview( 100,
                            parent=(progress_preview, 100*prog2/total, 100*prog3/total)),
                        )

    if sigmas3 is not None:
        is_first_stage = (sigmas1 is None and sigmas2 is None)
        is_last_stage  = True
        comfy_latent = adjust_latent_size(comfy_latent, stage3_latent_size)
        comfy_latent = _stage3_core(comfy_latent, model, positive_stg3, negative,
                        cfg                 = cfg,
                        sigmas              = sigmas3,
                        sampler             = samplers[2]   if samplers   and len(samplers)>2   else DEFAULT_SAMPLER,
                        sampler_b           = samplers_b[2] if samplers_b and len(samplers_b)>2 else None,
                        sampler_b_start     = samplers_b_start,
                        base_step           = stage3_base_step,
                        add_noise           = (is_first_stage and start_with_noise) or stage3_start_from_beginning,
                        force_final_denoise = (is_last_stage  and end_with_denoise),
                        noise_seed          = 696969,
                        noise_scale         = 1.0,
                        noise_bias          = 0,
                        extra_noise_freqs   = extra_noise_freqs [2:],
                        extra_noise_scales  = extra_noise_scales[2:],
                        progress_preview = ProgressPreview( 100,
                            parent=(progress_preview, 100*prog3/total, 100*total/total)),
                        )
    return comfy_latent


#============================ Z-SAMPLER STAGES =============================#

def _stage1_core(comfy_latent : ComfyLatent,
                 model        : ComfyModel,
                 positive     : ComfyConditioning,
                 negative     : ComfyConditioning,
                 *,
                 cfg                 : float,
                 sigmas              : torch.Tensor,
                 sampler             : comfy.samplers.KSAMPLER,
                 sampler_b           : comfy.samplers.KSAMPLER | None,
                 sampler_b_start     : int,
                 base_step           : int,
                 add_noise           : bool,
                 force_final_denoise : bool,
                 noise_seed          : int,
                 noise_scale         : torch.Tensor | float | int = 1.0,
                 noise_bias          : torch.Tensor | float | int = 0.0,
                 extra_noise_freqs   : tuple[int,...  ] | int     = 0,
                 extra_noise_scales  : tuple[float,...] | float   = 0,
                 progress_preview    : ProgressPreview | None     = None,
                 ) -> ComfyLatent:

    latents       : torch.Tensor        = comfy_latent["samples"]
    noise_mask    : torch.Tensor | None = comfy_latent.get("noise_mask")
    batch_subseeds: list[int]| None     = comfy_latent.get("batch_index")

    latents = _custom_denoising(latents, model, positive, negative,
                                cfg                 = cfg,
                                sigmas              = sigmas,
                                sampler             = sampler,
                                sampler_b           = sampler_b,
                                sampler_b_start     = sampler_b_start,
                                base_step           = base_step,
                                noise_scale         = noise_scale if add_noise else 0,
                                noise_bias          = noise_bias  if add_noise else 0,
                                noise_mask          = noise_mask,
                                noise_seed          = noise_seed,
                                batch_subseeds      = batch_subseeds,
                                extra_noise_freqs   = extra_noise_freqs,
                                extra_noise_scales  = extra_noise_scales,
                                fix_empty_latent    = True,
                                keep_masked_area    = True,
                                force_final_denoise = force_final_denoise,
                                progress_preview = progress_preview
                                )

    comfy_latent = comfy_latent.copy()
    comfy_latent["samples"] = latents
    return comfy_latent


def _stage2_core(comfy_latent : ComfyLatent,
                 model        : ComfyModel,
                 positive     : ComfyConditioning,
                 negative     : ComfyConditioning,
                 *,
                 cfg                 : float,
                 sigmas              : torch.Tensor,
                 sampler             : comfy.samplers.KSAMPLER,
                 sampler_b           : comfy.samplers.KSAMPLER | None,
                 sampler_b_start     : int,
                 base_step           : int,
                 add_noise           : bool,
                 force_final_denoise : bool,
                 noise_seed          : int,
                 noise_scale         : torch.Tensor | float | int = 1.0,
                 noise_bias          : torch.Tensor | float | int = 0.0,
                 extra_noise_freqs   : tuple[int,...  ] | int     = 0,
                 extra_noise_scales  : tuple[float,...] | float   = 0,
                 scramble_counts     : tuple[int,int,int,int]     = (0, 0, 0, 0),
                 scramble_intensity  : float                      = 1.0,
                 preproc_steps       : int                        = 0,
                 preproc_positive    : ComfyConditioning | None   = None,
                 preproc_negative    : ComfyConditioning | None   = None,
                 progress_preview    : ProgressPreview | None     = None,
                 ) -> ComfyLatent:

    latents       : torch.Tensor        = comfy_latent["samples"]
    noise_mask    : torch.Tensor | None = comfy_latent.get("noise_mask")
    batch_subseeds: list[int]| None     = comfy_latent.get("batch_index")

    original_noise_scale = noise_scale
    original_noise_bias  = noise_bias

    # force positive/negative pre-process conditioning to defaults if not provided by user
    if preproc_positive is None:
        preproc_positive = positive
    if preproc_negative is None:
        preproc_negative = negative

    # calculate the step progression to set the progress bar speed
    prog  = [ 0, *( i+1 for i in range(preproc_steps)), preproc_steps+_num_steps(sigmas) ]
    total = prog[-1]

    # == PRE-PROCESSING 1 ==
    # if requested, scramble the input latent image as a first process
    if any(scramble_counts) and scramble_intensity > 0.0:

        # measure the mean and standard deviation of the original latent
        original_mean = latents.mean(dim=_HEIGHT_WIDTH_DIMS, keepdim=True)
        original_std  = latents.std (dim=_HEIGHT_WIDTH_DIMS, keepdim=True)

        # build the scrambled latent and either replace or blend in-place
        scrambled = accumulate_edge_fragments(latents, counts=scramble_counts, seed=noise_seed)
        if scramble_intensity >= 1.0:
            latents = scrambled
        else:
            latents.lerp_(scrambled, scramble_intensity)
            del scrambled

        # measure the mean and standard deviation of the resulting latent
        result_mean = latents.mean(dim=_HEIGHT_WIDTH_DIMS, keepdim=True)
        result_std  = latents.std (dim=_HEIGHT_WIDTH_DIMS, keepdim=True)

        # safe scale factor: avoids NaN/inf when the result has zero deviation
        scale = original_std / result_std.clamp_min(1e-6)
        scale = torch.where(result_std > 1e-6, scale, torch.ones_like(scale))

        # re-normalize in-place, restoring the original mean and standard deviation
        latents.sub_(result_mean).mul_(scale).add_(original_mean)


    # == PRE-PROCESSING 2 ==
    # if requested, run preprocess sampling steps with high sigmas (0.949)
    # to try and give more coherence to the image
    for i in range(preproc_steps):
        latents = _custom_denoising(latents, model, preproc_positive, preproc_negative,
                                    cfg                 = cfg,
                                    sigmas              = torch.tensor( (0.949, 0.000 ) ) if i==0 else sigmas[:2],
                                    sampler             = sampler,
                                    sampler_b           = sampler_b,
                                    sampler_b_start     = sampler_b_start,
                                    base_step           = base_step,
                                    noise_scale         = original_noise_scale if add_noise else 0,
                                    noise_bias          = original_noise_bias  if add_noise else 0,
                                    noise_mask          = noise_mask,
                                    noise_seed          = noise_seed + i,
                                    batch_subseeds      = batch_subseeds,
                                    extra_noise_freqs   = 1024 if i==0 else 0,  # 64
                                    extra_noise_scales  =  0.8 if i==0 else 0,  # 4.0
                                    fix_empty_latent    = True,
                                    keep_masked_area    = True,
                                    force_final_denoise = True,
                                    progress_preview    = ProgressPreview(100,
                                        parent=(progress_preview, 100*prog[i]/total, 100*prog[i+1]/total))
                                    )
        # after the first iteration,
        # all other iterations (including the one outside the loop) should add noise
        add_noise   = True
        noise_scale = 1.0
        noise_bias  = noise_bias

    # == DEFAULT SAMPLING ==
    # always run the sampler using the original sigmas
    latents = _custom_denoising(latents, model, positive, negative,
                                cfg                 = cfg,
                                sigmas              = sigmas,
                                sampler             = sampler,
                                sampler_b           = sampler_b,
                                sampler_b_start     = sampler_b_start,
                                base_step           = base_step,
                                noise_scale         = noise_scale if add_noise else 0,
                                noise_bias          = noise_bias  if add_noise else 0,
                                noise_mask          = noise_mask,
                                noise_seed          = noise_seed + preproc_steps,
                                batch_subseeds      = batch_subseeds,
                                extra_noise_freqs   = extra_noise_freqs,
                                extra_noise_scales  = extra_noise_scales,
                                fix_empty_latent    = True,
                                keep_masked_area    = True,
                                force_final_denoise = force_final_denoise,
                                progress_preview    = ProgressPreview(100,
                                    parent=(progress_preview, 100*prog[-2]/total, 100*prog[-1]/total))
                                )
    out = comfy_latent.copy()
    out["samples"] = latents
    return out


def _stage3_core(comfy_latent : ComfyLatent,
                 model        : ComfyModel,
                 positive     : ComfyConditioning,
                 negative     : ComfyConditioning,
                 *,
                 cfg                 : float,
                 sigmas              : torch.Tensor,
                 sampler             : comfy.samplers.KSAMPLER,
                 sampler_b           : comfy.samplers.KSAMPLER | None,
                 sampler_b_start     : int,
                 base_step           : int,
                 add_noise           : bool,
                 force_final_denoise : bool,
                 noise_seed          : int,
                 noise_scale         : torch.Tensor | float | int = 1.0,
                 noise_bias          : torch.Tensor | float | int = 0.0,
                 extra_noise_freqs   : tuple[int,...  ] | int     = 0,
                 extra_noise_scales  : tuple[float,...] | float   = 0,
                 progress_preview    : ProgressPreview | None     = None,
                 ) -> ComfyLatent:

    latents       : torch.Tensor        = comfy_latent["samples"]
    noise_mask    : torch.Tensor | None = comfy_latent.get("noise_mask")
    batch_subseeds: list[int] | None    = comfy_latent.get("batch_index")

    latents = _custom_denoising(latents, model, positive, negative,
                                cfg                 = cfg,
                                sigmas              = sigmas,
                                sampler             = sampler,
                                sampler_b           = sampler_b,
                                sampler_b_start     = sampler_b_start,
                                base_step           = base_step,
                                noise_scale         = noise_scale if add_noise else 0,
                                noise_bias          = noise_bias  if add_noise else 0,
                                noise_mask          = noise_mask,
                                noise_seed          = noise_seed,
                                batch_subseeds      = batch_subseeds,
                                extra_noise_freqs   = extra_noise_freqs,
                                extra_noise_scales  = extra_noise_scales,
                                fix_empty_latent    = False,
                                keep_masked_area    = True,
                                force_final_denoise = force_final_denoise,
                                progress_preview = progress_preview
                                )
    comfy_latent = comfy_latent.copy()
    comfy_latent["samples"] = latents
    return comfy_latent


def _custom_denoising(latents     : torch.Tensor,
                      model       : ComfyModel,
                      positive    : ComfyConditioning,
                      negative    : ComfyConditioning,
                      /,*,
                      cfg                 : float,
                      sigmas              : torch.Tensor,
                      sampler             : comfy.samplers.KSAMPLER,
                      sampler_b           : comfy.samplers.KSAMPLER | None    = None,
                      sampler_b_start     : int                               = 9999,
                      base_step           : int                               = 0,
                      noise_scale         : torch.Tensor | float | int | None = None,
                      noise_bias          : torch.Tensor | float | int | None = None,
                      noise_mask          : torch.Tensor | None               = None,
                      noise_seed          : int,
                      batch_subseeds      : list[int] | None                  = None,
                      extra_noise_freqs   : tuple[int,...] | int              = 0,
                      extra_noise_scales  : tuple[float,...] | float          = 0,
                      fix_empty_latent    : bool                              = True,
                      keep_masked_area    : bool                              = False,
                      force_final_denoise : bool                              = False,
                      progress_preview    : ProgressPreview | None            = None,
                      ) -> torch.Tensor:
    """
    Sampler function for iterative denoising of latent images using the provided sigmas.

    Args:
        latents             : Tensor containing latent images, shape: [batch_size, channels, height, width]
        model               : ComfyUI MODEL obj representing the model to use for denoising.
        positive            : Positive prompt/conditioning applied to the model during denoising.
        negative            : Negative prompt/conditioning applied to the model during denoising.
        cfg                 : Classifier-free guidance scale that controls the strength of negative prompts.
                               A value of 1.0 means the negative prompt has no effect on generation.
        sigmas              : Sigma values for each diffusion process step (can be list or torch.Tensor).
        sampler             : ComfyUI object representing the sampler used for each denoising step.
        noise_scale         : The scale factor applied to the initial noise.
                               (where 0.0 = no-noise; 1.0 = standard deviation; None = standard deviation)
                               Can be a tensor, scalar, or None.
                               If tensor, it must have shape [batch_size, channels, 1, 1].
        noise_bias          : The constant bias applied to the initial noise.
                               (where 0.0 = no-bias; 1.0 = are you crazy??!; None = no-bias)
                               Can be a tensor, scalar, or None.
                               If tensor, it must have shape [batch_size, channels, 1, 1].
        noise_mask          : Optional tensor containing the inpainting mask.
        noise_seed          : The seed used to generate random noise.
        batch_subseeds      : Optional list of small integers (0, 1, 2, …) that act as virtual seeds
                               for every image in the batch. Repetitions are allowed; repeated indices
                               yield identical noise for those images. If `None` or empty, every sample
                               receives independent noise.
        extra_noise_freqs   : Optional frequencies of the extra noise injected into the latent before starting
                               the denoising process. These frequencies determine the granularity of the injected
                               noise. For example, a value of 1024 means noise is injected into every pixel,
                               while a value of 512 means noise is injected every second pixel, with intermediate
                               pixels being interpolated. Lower frequency values result in smoother noise
                               transitions across the image. (This parameter works together with `extra_noise_scales`)
        extra_noise_scales  : Optional intensities of the extra noise injected into the latent before starting
                               the denoising process. This parameter works together with `extra_noise_freqs`, each
                               value sets the intensity of the noise for the frequency at the same position.
                               A value of 0.0 means no noise is injected at that frequency.
        fix_empty_latent    : If True, fixes empty latent images to have the shape required for the model,
                               using `comfy.sample.fix_empty_latent_channels(..)`. Defaults to `True`.
        keep_masked_area    : If True, the masked area of the latent image will be kept unchanged.
                               Comfyui tries to keep masked area unchanged when there's a mask active
                               but activating this flag we're sure that no change will happen at all.
        force_final_denoise : If `True`, forces the final denoising step to zero out residual noise,
                               use `False` (default) for chaining samplers to preserve noise for the next stage.
        progress_preview    : Optional `ProgressPreview` object used to track and display the sampling
                               progress of this denoising process. Defaults to `None` (no progress reporting).

    Returns:
        A tensor with the updated latent image data after denoising,

    Notes:
        - The noise initially added has the amplitude of `noise_scale` and the bias from `noise_bias`.
          If noise_scale and noise_bias are both 0.0, no noise will be added.
        - The `progress_preview` object is wrapped internally as the callback passed to
          `comfy.sample.sample_custom(..)`, so the progress reported by comfyui is scaled to
          the 0-100 range of the parent progress preview.
    """
    # rename parameter sampler -> sampler_a (to prevent its accidental misuse)
    sampler_a = sampler
    del sampler

    # if sigmas is a list then convert it to tensor
    if isinstance(sigmas, (list,tuple)):
        sigmas = torch.tensor(sigmas, device='cpu')

    # if `noise_bias` is a torch.Tensor
    # then it should have shape [batch_size, channels, 1, 1]
    if isinstance(noise_bias, torch.Tensor):
        if noise_bias.ndim != 4 or noise_bias.shape[2:] != (1, 1):
            raise ValueError(f"Invalid `noise_bias` shape: expected [batch_size, channels, 1, 1], "
                                f"but got {list(noise_bias.shape)}")

    # if `noise_scale` is a torch.Tensor
    # then it should have shape [batch_size, channels, 1, 1]
    if isinstance(noise_scale, torch.Tensor):
        if noise_scale.ndim != 4 or noise_scale.shape[2:] != (1, 1):
            raise ValueError(f"Invalid `noise_scale` shape: expected [batch_size, channels, 1, 1], "
                                f"but got {list(noise_scale.shape)}")

    # if `noise_bias` or `noise_scale` is zero scalar then ignore it
    if isinstance(noise_bias, (float,int)) and noise_bias == 0:
        noise_bias = None
    if isinstance(noise_scale, (float,int)) and noise_scale == 1:
        noise_scale = None

    # adjust any empty latent to have the shape required by the model
    if fix_empty_latent:
        latents = comfy.sample.fix_empty_latent_channels(model, latents)

    # store original values in case the user is doing inpainting with a mask
    original_samples : torch.Tensor | None = latents
    original_mask    : torch.Tensor | None = noise_mask

    # apply extra noise injection if it was required
    if extra_noise_scales and extra_noise_freqs:
        latents = inject_freq_noise(latents,
                                    seed         = noise_seed,
                                    noise_freqs  = extra_noise_freqs,
                                    noise_scales = extra_noise_scales,
                                    )

    # force a full denoising (with the last sigma to zero) if it was required
    if force_final_denoise and sigmas[-1] != 0:
        sigmas = sigmas.clone()
        sigmas[-1] = 0


    # generate the noise needed by `comfy.sample.sample_custom(..)`;
    # if both `noise_scale` and `noise_bias` are 0, then no noise is generated
    # the "comfy_noise_is_zero" flag marks when the tensor contains all zeros
    comfy_noise_is_zero : bool
    comfy_noise         : torch.Tensor
    if isinstance(noise_scale, (float,int)) and noise_scale == 0 and noise_bias is None:
        comfy_noise_is_zero = True
        comfy_noise = torch.zeros_like(latents, device="cpu")
    else:
        comfy_noise_is_zero = False
        comfy_noise = generate_noise(noise_seed, latents.shape,
                                     noise_bias     = noise_bias,
                                     noise_scale    = noise_scale,
                                     batch_subseeds = batch_subseeds,
                                     dtype          = latents.dtype,
                                     layout         = latents.layout,
                                     device         = "cpu")

    # read the progress-bar flag directly from the ComfyUI configuration
    disable_pbar = not getattr(comfy.utils, "PROGRESS_BAR_ENABLED", True)

    # split the sigma sequence into two parts when the sampler must be changed midway
    # `sigmas_a` is denoised with the primary sampler
    # `sigmas_b` is denoised with the alternative sampler (`sampler_b`)
    sigmas_a = sigmas
    sigmas_b = None
    if sampler_b is not None:
        sigmas_a = truncate_sigmas_by_step_range( sigmas, step_range=(   0, sampler_b_start), base_step=base_step )
        sigmas_b = truncate_sigmas_by_step_range( sigmas, step_range=(sampler_b_start, 9999), base_step=base_step )

    steps   = _num_steps(sigmas)
    steps_a = _num_steps(sigmas_a)
    steps_b = _num_steps(sigmas_b)

    # generates the denoised latent using a native function from comfyui
    comfy_noise_must_be_reset = False
    if (sampler_a is not None) and (sigmas_a is not None):
        comfy_noise_must_be_reset = True

        progress_wrapper = ProgressPreview( steps_a, parent=(progress_preview, 100*(0+1)/steps, 100*(steps_a+1)/steps) )
        latents          = comfy.sample.sample_custom(model, comfy_noise, cfg,
                                                      sampler_a, sigmas_a,
                                                      positive, negative, latents,
                                                      seed         = noise_seed+1,
                                                      noise_mask   = noise_mask,
                                                      disable_pbar = disable_pbar,
                                                      callback     = progress_wrapper)

    # generates the denoised latent using a native function from comfyui
    if (sampler_b is not None) and (sigmas_b is not None):
        if comfy_noise_must_be_reset and (not comfy_noise_is_zero):
            comfy_noise = torch.zeros_like(comfy_noise, device="cpu")

        progress_wrapper = ProgressPreview( steps_b, parent=(progress_preview, 100*(steps_a+1)/steps, 100*(steps+1)/steps) )
        latents          = comfy.sample.sample_custom(model, comfy_noise, cfg,
                                                      sampler_b, sigmas_b,
                                                      positive, negative, latents,
                                                      seed         = noise_seed+2,
                                                      noise_mask   = noise_mask,
                                                      disable_pbar = disable_pbar,
                                                      callback     = progress_wrapper)

    # when there's an inpainting mask, it seems like comfyui does not merge the
    # original image at the end of `sample_custom(..)`, so we manually merge it here
    if keep_masked_area and (original_mask is not None) and (original_samples is not None):
        original_mask = comfy.sampler_helpers.prepare_mask( original_mask, original_samples.shape, original_samples.device)
        if original_mask is not None:
            latents = latents * original_mask + ( 1.0 - original_mask ) * original_samples

    return latents


#============================ NOISE PROCESSING =============================#

def estimate_initial_noise_features(comfy_latent : ComfyLatent,
                                    model        : ComfyModel,
                                    positive     : ComfyConditioning,
                                    negative     : ComfyConditioning,
                                    *,
                                    seed         : int,
                                    sampler      : comfy.samplers.KSAMPLER,
                                    sigmas       : list | torch.Tensor,
                                    sample_bias  : float = 0.0,
                                    sample_scale : float = 0.1,
                                    sample_size  : tuple[int, int] | None = None,
                                    progress_preview: ProgressPreview
                                    ) -> tuple[torch.Tensor, torch.Tensor]:
    """
    Calculates bias and scale of the resultant latent image after denoising.

    The bias and scale are determined by denoising a pure noise sample with the
    provided sigma values, then calculating the mean and standard deviation
    across each channel of the resulting latent image.

    Args:
        latent_image : Dictionary containing information about the initial latent image,
                       only its width and height are used.
        model        : ComfyUI object representing the model to use for denoising.
        seed         : The seed used to generate random noise.
        positive     : Positive prompts or conditioning applied to the model during denoising.
        negative     : Negative prompts or conditioning applied to the model during denoising.
        sampler      : ComfyUI object representing the sampler used for each denoising step.
        sigmas       : Sigma values for each diffusion process step (can be list or torch.Tensor).
        sample_size  : The size of the latent to sample. If `None`, the size of the original latent image is used.
        sample_bias  : The bias of the pure noise sample before denoising.
        sample_scale : The scale of the pure noise sample before denoising.
        progress_preview: An object for reporting progress.

    Returns:
        A tuple containing two tensors:
        - The calculated noise bias, tensor of shape [batch_size, channels, 1, 1].
        - The calculated noise scale, tensor of shape [batch_size, channels, 1, 1].
    """
    latents: torch.Tensor | None = comfy_latent.get("samples")
    if latents is None:
        raise ValueError("comfy_latent must contain 'samples' key")

    # force sigmas to be a torch.Tensor
    if isinstance(sigmas, list):
        sigmas = torch.tensor(sigmas, device='cpu')

    # if sample_size is supplied,
    # the 'latents' is replaced by an empty one of the specified size
    if isinstance(sample_size, (tuple,list)) and len(sample_size)>=2:
        width, height = sample_size[0], sample_size[1]
        if width>=8 and height>=8:
            latents_shape = latents.shape[:-2] + ( height, width )
            latents = torch.zeros(latents_shape, dtype=latents.dtype, layout=latents.layout, device="cpu")

    # run the sampler on pure noise and calculate the mean of the result
    latents = _custom_denoising(latents, model, positive, negative,
                                   cfg                 = 1.0,
                                   sigmas              = sigmas,
                                   sampler             = sampler,
                                   noise_scale         = sample_scale,
                                   noise_bias          = sample_bias,
                                   noise_seed          = seed,
                                   force_final_denoise = False,
                                   progress_preview = progress_preview
                                   )
    bias  = latents.mean(dim=[2, 3], keepdim=True)
    scale = latents.std (dim=[2, 3], keepdim=True)
    return bias, scale


#================================= HELPERS =================================#

def _num_steps(sigmas: torch.Tensor | None) -> int:
    """Returns the number of sampling steps represented in the sigmas tensor."""
    return sigmas.shape[-1]-1 if sigmas is not None else 0


def _valid_conditioning(conditioning: ComfyConditioning | None, *,
                        default     : ComfyConditioning
                        ) -> ComfyConditioning:
    """
    Returns the provided comfyui conditioning if it is valid, otherwise returns the default.
    Args:
        conditioning        : The conditioning to be validated.
        default_conditioning: The fallback conditioning to use if the provided one is invalid.
    Returns:
        A valid comfyui conditioning, either from the input or the default.
    """
    if isinstance(conditioning,(list,tuple)) and len(conditioning) > 0:
        return conditioning
    return default

def _calc_sample_size(original_size: tuple[int,int], scale: float) -> tuple[int,int]:
    """Calculate the sample size based on the original size and the scale factor."""
    return (int(original_size[0] * scale), int(original_size[1] * scale))


#============================== SIGMA PRESETS ==============================#

# Sigmas are divided into 3 stages:
#
#   Stages 1 and 2 combined function similarly to a standard denoising process,
#   but with two key conditions:
#     - stage 1 always has fixed sigmas regardless of the total number of steps used.
#     - there's a jump-back in sigmas between stage 1 and stage 2, there's no continuity.
#       I'm not sure why it works, but after hundreds of tests where the final image
#       consistently had better quality, I had to accept that this was a rule and it
#       needed to be this way.
#
#   Once stages 1 and 2 are complete (acting as a standard denoising process), stage 3 begins.
#   This is essentially a refining stage, where we go back with the sigmas, add the corresponding
#   noise, and then do denoising from there.
#
#   Since the penultimate sigma of Stage 2 is always larger than the first sigma of Stage 3,
#   the transition from Stage 2 to Stage 3 can also be thought of as applying an "Euler-ancestral"
#   sampling method instead of the standard "Euler", but only for that single step between stages.
#
BRAVO_SIGMA_PRESET = (
    (###3steps
        (0.991, 0.920),                             #< +1 step
        (0.942, 0.000),                             #< +1 step  | = 2 generation steps
        (0.710, 0.000),                             #< +1 step  | + 1 refiner step
    ),(#4steps
        (0.991, 0.920),                             #< +1 step
        (0.935, 0.789, 0.000),                      #< +2 steps | = 3 generation steps
        (0.710, 0.000),                             #< +1 step  | + 1 refiner step
    ),(#5steps
        (0.991, 0.920),                             #< +1 step
        (0.935, 0.789, 0.000),                      #< +2 steps | = 3 generation steps
        (0.658, 0.302, 0.000),                      #< +2 steps | + 2 refiner steps
    ),(#6steps
        (0.991, 0.920),                             #< +1 step
        (0.935, 0.770, 0.690, 0.000),               #< +3 steps | = 4 generation steps
        (0.658, 0.302, 0.000),                      #< +2 steps | + 2 refiner steps
    ),(#7steps
        (0.991, 0.920),                             #< +1 step
        (0.935, 0.900, 0.875, 0.800, 0.000),        #< +4 steps | = 5 generation steps
        (0.658, 0.302, 0.000),                      #< +2 steps | + 2 refiner steps
    ),(#8steps
        (0.991, 0.920),                             #< +1 step
        (0.935, 0.900, 0.875, 0.820, 0.750, 0.000), #< +5 steps | = 6 generation steps
        (0.658, 0.302, 0.000),                      #< +2 steps | + 2 refiner steps
    ),(#9steps
        (0.991, 0.920),                             #< +1 step
        (0.935, 0.900, 0.875, 0.820, 0.750, 0.000), #< +5 steps | = 6 generation steps
        (0.658, 0.4556, 0.200, 0.000),              #< +3 steps | + 3 refiner steps
    )
)
ALPHA_SIGMA_PRESET = (
    (###3steps
        (0.991, 0.980, 0.920),                      #< +2 steps
        (0.942, 0.000),                             #< +1 step  | = 3 generation steps
        None,                                       #< (no refiner)
    ),(#4steps
        (0.991, 0.980, 0.920),                      #< +2 steps
        (0.942, 0.000),                             #< +1 step  | = 3 generation steps
        (0.790, 0.000),                             #< +1 step  | + 1 refiner step
    ),(#5steps
        (0.991, 0.980, 0.920),                      #< +2 steps
        (0.942, 0.780, 0.000),                      #< +2 steps | = 4 generation steps
        (0.620, 0.000),                             #< +1 step  | + 1 refiner step
    ),(#6steps
        (0.991, 0.980, 0.920),                      #< +2 steps
        (0.942, 0.780, 0.000),                      #< +2 steps | = 4 generation steps
        (0.658, 0.302, 0.000),                      #< +2 steps | + 2 refiner steps
    ),(#7steps
        (0.991, 0.980, 0.920),                      #< +2 steps
        (0.935, 0.892, 0.760, 0.000),               #< +3 steps | = 5 generation steps
        (0.658, 0.302, 0.000),                      #< +2 steps | + 2 refiner steps
    ),(#8steps
        (0.991, 0.980, 0.920),                      #< +2 steps
        (0.935, 0.900, 0.875, 0.750, 0.000),        #< +4 steps | = 6 generation steps
        (0.658, 0.302, 0.000),                      #< +2 steps | + 2 refiner steps
    ),(#9steps
        (0.991, 0.980, 0.920),                      #< +2 steps
        (0.935, 0.900, 0.875, 0.750, 0.000),        #< +4 steps | = 6 generation steps
        (0.658, 0.456, 0.200, 0.000),               #< +3 steps | + 3 refiner steps
    )
)

SIGMA_PRESETS_BY_NAME = {
    "alpha"  : ALPHA_SIGMA_PRESET,
    "bravo"  : BRAVO_SIGMA_PRESET,
}

#=== DISCARDED SIGMA PRESETS ===
#
# C_SIGMA_PRESET = (
#     (   (0.992, 0.977, 0.917),                #< 2 steps
#         (0.948, 0.000),                       #< 1 step  (=3 generation steps)
#         None,                                 #< (no refiner)
#     ),(
#         (0.992, 0.977, 0.917),                #< 2 steps
#         (0.948, 0.000),                       #< 1 step  (=3 generation steps)
#         (0.700, 0.000),                       #< 1 step  (+1 refiner step)
#     ),(
#         (0.992, 0.977, 0.917),                #< 2 steps
#         (0.948, 0.740, 0.000),                #< 2 steps (=4 generation steps)
#         (0.700, 0.000),                       #< 1 step  (+1 refiner step)
#     ),(
#         (0.992, 0.977, 0.917),                #< 2 steps
#         (0.948, 0.828, 0.570, 0.000),         #< 3 steps (=5 generation steps)
#         (0.700, 0.000),                       #< 1 step  (+1 refiner step)
#     ),(
#         (0.992, 0.977, 0.917),                #< 2 steps
#         (0.948, 0.828, 0.570, 0.000),         #< 3 steps (=5 generation steps)
#         (0.700, 0.280, 0.000),                #< 2 steps (+2 refiner steps)
#     ),(
#         (0.992, 0.977, 0.917),                #< 2 steps
#         (0.948, 0.858, 0.725, 0.540, 0.000),  #< 4 steps (=6 generation steps)
#         (0.700, 0.280, 0.000),                #< 2 steps (+2 refiner steps)
#     ),(
#         (0.992, 0.977, 0.917),                #< 2 steps
#         (0.948, 0.858, 0.725, 0.540, 0.000),  #< 4 steps (=6 generation steps)
#         (0.708, 0.586, 0.270, 0.000),         #< 3 steps (+3 refiner steps)
#     )
#)
#
# D_SIGMA_PRESET = (
#     (
#         (0.990, 0.981, 0.911),                #< 2 steps
#         (0.943, 0.850, 0.775, 0.640, 0.000),  #< 4 steps (=6 generation steps)
#         (0.608, 0.486, 0.270, 0.000),         #< 3 steps (+3 refiner steps)
#     )
# )
# E_SIGMA_PRESET = (
#     (
#         (0.990, 0.980, 0.913),                #< 2 steps
#         (0.941, 0.858, 0.725, 0.540, 0.000),  #< 4 steps (=6 generation steps)
#         (0.708, 0.586, 0.270, 0.000),         #< 3 steps (+3 refiner steps)
#     )
# )
#
# Alternative 8/7-step sigma sequences discarded in the early stages of development
# if steps==8:
#     sigma0  = 1.000
#     sigmas1 = [0.991, 0.980, 0.920]
#     sigmas2 = [0.935, 0.8916, 0.7895, 0.000],
#     sigmas3 = [0.6582, 0.3019, 0.0000]
# if steps==7:
#     sigma0  = 1.000
#     sigmas1 = [0.991, 0.980, 0.920]
#     sigmas2 = [0.935, 0.770, 0.000]
#     sigmas3 = [0.6582, 0.3019, 0.0000]
#
