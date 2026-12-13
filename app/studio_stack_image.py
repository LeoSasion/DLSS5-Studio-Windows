"""Encode an entire still-image NR chain for one native invocation."""


def layer_args(layers) -> list[str]:
    """Order is the native --nr-image-layer contract. Stability is video-only."""
    if len(layers) > 5:
        raise ValueError("图片最多支持 5 层神经渲染")
    args = []
    for layer in layers:
        values = (
            layer.preset, layer.style, layer.intensity, layer.local_structure,
            layer.local_tone, layer.global_tone, layer.skin, layer.detail,
            layer.color, layer.render_scale, layer.protect_skin,
            layer.protect_highlights, int(layer.edge_aware),
        )
        args.extend(["--nr-image-layer", ",".join(map(str, values))])
    return args
