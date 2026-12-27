"""Shared layer protocol and editable starting points for Studio."""
import json

from pydantic import BaseModel, ConfigDict, Field


class Layer(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True, validate_default=True)
    preset: int = Field(2, ge=1, le=3)
    style: int = Field(1, ge=0, le=2)
    intensity: float = Field(1, ge=0, le=2)
    local_structure: float = Field(1, ge=0, le=2)
    local_tone: float = Field(1, ge=0, le=2)
    global_tone: float = Field(1, ge=0, le=2)
    skin: float = Field(1, ge=0, le=2)
    detail: float = Field(1, ge=0, le=2)
    color: float = Field(1, ge=0, le=1)
    render_scale: float = Field(1, ge=.5, le=1)
    stability: float = Field(0, ge=0, le=1)
    protect_skin: float = Field(0, ge=0, le=1)
    protect_highlights: float = Field(0, ge=0, le=1)
    edge_aware: bool = False


def parse_layers(raw: str) -> list[dict]:
    values = json.loads(raw)
    if not isinstance(values, list) or len(values) > 5:
        raise ValueError("串联层数须在 1 到 5 之间，空列表表示常规增强。")
    return [Layer.model_validate(row).model_dump() for row in values]


def image_recipes():
    """Measured SDR still-image starting points. Leave output and global switches alone."""
    return [
        dict(id="portrait", name="人像保真",
             description="写实角色与低清人像。融合从 65% 降至 30%，提高末层肤色保护。放大看睫毛与面颊。",
             layers=[
                 Layer(detail=.65, color=.45, local_tone=.2, skin=.2, protect_skin=.5,
                       protect_highlights=.9).model_dump(),
                 Layer(detail=.3, color=.25, local_tone=0, local_structure=1.1, skin=0,
                       protect_skin=.65, protect_highlights=.95).model_dump(),
             ]),
        dict(id="cel", name="平涂轻修",
             description="线稿与大色块。两层保持完整尺寸，色彩融合只用 15% 和 5%。检查眼线与发梢。",
             layers=[
                 Layer(preset=1, detail=.3, color=.15, local_structure=.7, local_tone=0, global_tone=0,
                       skin=0, protect_skin=.8, protect_highlights=1).model_dump(),
                 Layer(detail=.15, color=.05, local_structure=.65, local_tone=0, global_tone=0,
                       skin=0, protect_skin=.85, protect_highlights=1).model_dump(),
             ]),
        dict(id="landscape", name="夜景护光",
             description="灯火、雨景与建筑。两层都保护高光，融合从 55% 降至 25%。观察窗灯和暗处的纹理。",
             layers=[
                 Layer(detail=.55, color=.4, local_tone=.3, global_tone=.15, skin=0,
                       protect_highlights=1).model_dump(),
                 Layer(detail=.25, color=.2, local_tone=0, global_tone=.15, skin=0,
                       protect_highlights=1).model_dump(),
             ]),
        dict(id="scenery", name="山水层次",
             description="雪峰、林木与远山。首层以 75% 推理并重建边缘，后两层回到完整尺寸。留意天空是否偏色。",
             layers=[
                 Layer(detail=.45, color=.45, render_scale=.75, edge_aware=True, local_tone=0,
                       global_tone=.2, skin=0, protect_highlights=.95).model_dump(),
                 Layer(preset=1, detail=.25, color=.3, local_structure=1.1, local_tone=0,
                       global_tone=.2, skin=0, protect_highlights=1).model_dump(),
                 Layer(detail=.15, color=.15, local_structure=1.1, local_tone=0,
                       global_tone=.2, skin=0, protect_highlights=1).model_dump(),
             ]),
    ]


THREAD = "https://www.reddit.com/r/DLSS/comments/1y2pfaa/dlss_5_how_do_you_get_the_best_image_quality/"
PLAYER = "https://github.com/2600th/dlss5-video-player/blob/main/docs/USAGE.md"
CHAIN = "https://github.com/aiplatforms-ru/ComfyUI-DLSS5-Neural-Rendering#inputs-and-video-behavior"
GUIDE = "https://github.com/CyanKe/dlssnr-filter/commit/0c5721519ec11023e4e921353a733111a4ff9436"


def recipes():
    """Return fresh copies. Jobs always store values, never a mutable recipe ID."""
    def layer(model=2, **params):
        return Layer(preset=model, **params).model_dump()

    def make(key, name, description, source, url, rows):
        return dict(id=key, name=name, description=description, source=source, url=url, layers=rows)

    def soft(model, scale, tone, amount, structure=1):
        return layer(model, render_scale=scale, edge_aware=scale < 1, local_tone=tone,
                     detail=amount, local_structure=structure, skin=.2, stability=.55,
                     protect_skin=.45, protect_highlights=.95, color=.65)

    split = [layer(local_tone=0, skin=0), layer(local_tone=.5, skin=0)]
    multi = [soft(2, .5, .35, .65), soft(1, .75, .15, .45, 1.1),
             soft(2, 1, 0, .35, 1.15), soft(1, .75, 0, .2), soft(2, 1, 0, .15)]
    return [
        make("half", "自然半色调", "局部色调 50%，其余按自然单层。", "r/DLSS · 玩家配方", THREAD,
             [layer(local_tone=.5)]),
        make("split", "双层分色调", "两层皮肤细节归零，局部色调从 0% 到 50%。", "r/DLSS · 玩家配方", THREAD, split),
        make("ac", "A → C 人物实验", "按玩家建议混合模型，沿用双层分色调。模型提示由运行库决定。", "r/DLSS · 组合试验", THREAD,
             [dict(row, preset=model) for row, model in zip(split, (1, 3))]),
        make("abfilm", "自然 → 电影", "A 自然接 B 电影，完整尺寸。省略游戏内的后处理。", "DLSS5-NR-Nexus · 风格组合",
             "https://github.com/williamstosh/DLSS5-NR-Nexus/blob/main/docs/USER_GUIDE.md",
             [layer(1), layer(2, style=2)]),
        make("strong", "三层强效", "局部色调 200%，局部结构 150%。强烈重塑，注意高光和人脸。", "dlss5-video-player · Strong", PLAYER,
             [layer(style=0, local_tone=2, local_structure=1.5) for _ in range(3)]),
        make("scales", "多尺度细节", "50% → 75% → 完整尺寸，逐层减弱融合。适合先试单帧。", "Studio · 边缘重建实验", GUIDE, multi[:3]),
        make("mix", "四层混合", "A → B → C → B，同一自然风格，便于观察模型差异。", "Studio · 串联实验", CHAIN,
             [layer(x) for x in (1, 2, 3, 2)]),
        make("soft5", "五层渐弱", "前三级逐步提高精度，后两层仅融合 20% 和 15%，保留高光。", "Studio · 多尺度实验", GUIDE, multi),
        make("five", "五层自然", "五次完整 B 模型请求，不降低融合。用于观察连续叠加，耗时较长。", "Studio · 串联实验", CHAIN,
             [layer() for _ in range(5)]),
    ]
