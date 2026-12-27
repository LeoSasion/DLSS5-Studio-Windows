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
    # Absent on ordinary layers to preserve existing job, cache and video identities.
    light_guard: float = Field(0, ge=0, le=1, exclude_if=lambda value: value == 0)
    denoise: float = Field(0, ge=0, le=1, exclude_if=lambda value: value == 0)
    edge_restore: float = Field(0, ge=0, le=1, exclude_if=lambda value: value == 0)


def parse_layers(raw: str) -> list[dict]:
    values = json.loads(raw)
    if not isinstance(values, list) or len(values) > 5:
        raise ValueError("串联层数须在 1 到 5 之间，空列表表示常规增强。")
    return [Layer.model_validate(row).model_dump() for row in values]


STRUCTURE = "https://www.reddit.com/r/DLSS/comments/1wbni06/favourite_dlss5_settings/"
DUO = "https://www.reddit.com/r/DLSS/comments/1xbqcjj/dlss5_lecram/"
THREAD = "https://www.reddit.com/r/DLSS/comments/1y2pfaa/dlss_5_how_do_you_get_the_best_image_quality/"


def image_recipes():
    """Measured still-image settings. Only explicitly labelled SDR recipes opt into auto mask."""
    def character(key, name, description, *layers, source=None, mask=False, category="character"):
        item = dict(id=key, category=category, name=name, description=description,
                    layers=[layer.model_dump() for layer in layers])
        if source:
            item["source"], item["url"] = source
        if mask:
            item["auto_mask"] = True
        return item

    # Cleanup happens before NR and does not diminish with the NR blend.
    photo = Layer(detail=.35, color=.1, local_tone=0, local_structure=1.2, skin=0,
                  light_guard=.9, denoise=1)
    cleanup = Layer(detail=.2, color=.05, local_tone=0, local_structure=1.1, skin=0,
                    light_guard=.95, denoise=.55)
    first = Layer(preset=1, detail=.9, color=.3, local_tone=0, local_structure=.85, skin=0,
                  protect_highlights=.95, light_guard=.8)
    second = Layer(preset=3, intensity=.8, detail=.3, color=.15, local_tone=.15, local_structure=.75,
                   skin=0, protect_highlights=1, light_guard=.9, edge_restore=.3)
    portrait = (
        first.model_copy(update={"skin": .2, "detail": .65}),
        second.model_copy(update={"skin": .15, "detail": .35, "edge_restore": .15}),
        Layer(preset=1, local_structure=.7, local_tone=0, skin=.1, detail=.2, color=.1,
              protect_skin=.35, protect_highlights=.95, light_guard=.95),
        second.model_copy(update={"detail": .1, "local_tone": 0.0, "edge_restore": 0.0}),
        second.model_copy(update={"detail": .05, "local_tone": 0.0, "edge_restore": .15}),
    )
    # Keep the final two C passes at zero skin detail. Very low colour blending can
    # amplify an almost black pixel's existing colour cast as it brightens.
    late = tuple(layer.model_copy(update={"detail": blend, "color": .8 if i >= 3 else layer.color})
                 for i, (layer, blend) in enumerate(zip(portrait, (.05, .1, .2, .6, .95), strict=True)))
    return [
        character("real3d", "写实 3D", "游戏人物与数字人。75% 推理接完整尺寸。两层局部色调归零，轻提发丝和衣领。",
                  Layer(detail=.8, color=.45, local_tone=0, local_structure=.7, skin=.45,
                        render_scale=.75, edge_aware=True, protect_skin=.2, protect_highlights=.9, light_guard=.75),
                  Layer(detail=.4, color=.2, local_tone=0, local_structure=.7, skin=.25,
                        protect_skin=.4, protect_highlights=.95, light_guard=.9, edge_restore=.4),
                  source=("r/DLSS · 参考零色调与 70% 结构", STRUCTURE)),
        character("cinematic", "CG 光影", "逆光和舞台布光。自然接电影，局部结构从 85% 降至 55%，减少明暗偏移。",
                  Layer(intensity=.8, detail=.85, color=.3, local_tone=.15, local_structure=.85, skin=.5,
                        protect_skin=.35, protect_highlights=.95, light_guard=.9),
                  Layer(style=2, intensity=.7, detail=.35, color=.15, local_tone=0, local_structure=.55, skin=.25,
                        protect_skin=.5, protect_highlights=1, light_guard=1, edge_restore=.35),
                  source=("r/DLSS · 双风格改调", DUO)),
        character("acface", "人像保护 A → C", "让发丝和衣料多保留细节，减少面部改动。两层皮肤细节归零，特写请检查眼下纹理。",
                  first, second, mask=True, source=("r/DLSS · 分色调改调", THREAD)),
        character("compressed3d", "低清 3D", "用于转码或反复缩放的游戏截图。首层降噪 65%，末层轻提轮廓。",
                  Layer(detail=.7, color=.1, local_tone=0, local_structure=1.35, skin=0, render_scale=.75,
                        edge_aware=True, protect_highlights=1, light_guard=.9, denoise=.65),
                  Layer(detail=.2, color=.05, local_tone=0, local_structure=1.1, skin=0, protect_skin=.25,
                        protect_highlights=1, light_guard=.95, edge_restore=.6)),
        character("softphoto", "轻微失焦", "照片干净但偏软。两层均不降噪。镜框有白边时，先把末层轮廓增强降至 50%。",
                  Layer(detail=.65, color=.25, local_tone=0, local_structure=.7, skin=0,
                        render_scale=.75, edge_aware=True, protect_skin=.2, protect_highlights=1, light_guard=.85),
                  Layer(detail=.35, color=.15, local_tone=0, local_structure=.7, skin=0,
                        protect_skin=.35, protect_highlights=1, light_guard=.95, edge_restore=.8)),
        character("grain", "轻度降噪", "实拍或胶片有细颗粒时，先用 60% 降噪。检查眼尾、笑纹和发丝。",
                  photo.model_copy(update={"denoise": .6})),
        character("jpeg", "压缩照片", "转存照片或小脸合影。单次降噪 85%，减轻色块。发丝过软可改用轻度降噪。",
                  photo.model_copy(update={"denoise": .85})),
        character("noisy", "高噪实拍", "降噪从 100% 降至 55%。睫毛变软时用第一层，暗部仍有密集颗粒再试暗部重噪。",
                  photo, cleanup),
        character("deepnoise", "暗部重噪", "保留原三层强降噪。适合大面积暗部密集颗粒。小脸、胡须和细镜框优先用高噪实拍。",
                  photo, cleanup.model_copy(update={"denoise": 1.0}),
                  cleanup.model_copy(update={"detail": .1, "denoise": 1.0, "protect_skin": .25, "protect_highlights": .25})),
        character("portrait5", "人像五层试调", "A → C → A → C → C，逐层减弱。先对比第 2 层和末层的眉眼、发丝。噪点多时先用高噪实拍。",
                  *portrait, mask=True, source=("Studio · 参考 A 与 C 混用", THREAD)),
        character("shade5", "五层后段增强", "适合明暗反差大的数字人。前三层轻处理，后两层加强。放大检查瞳孔和肤色，偏色时试人像保护。",
                  *late, mask=True, source=("Studio · 参考 A 与 C 混用", THREAD)),
        character("cinema70", "电影零色调", "单层电影风格，局部结构 70%，皮肤细节 50%。用来对照光影和轮廓。",
                  Layer(style=2, local_structure=.7, local_tone=0, skin=.5),
                  category="community", mask=True, source=("r/DLSS · 玩家参数，补 B 与遮罩", STRUCTURE)),
        character("dualstyle", "自然接电影", "按游戏参数近似，局部色调 80% → 60%，全量融合。脸部过暗可改用 CG 光影。",
                  Layer(intensity=.8, local_structure=.85, local_tone=.8, skin=.75),
                  Layer(style=2, intensity=.7, local_structure=.55, local_tone=.6, skin=.8),
                  category="community", mask=True, source=("r/DLSS · 双风格对照，补 B 与遮罩", DUO)),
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
