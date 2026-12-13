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
