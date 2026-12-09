# 机械处理与文件约定

以skill目录下 `scripts/grid_upscale.py` 为入口。Python换成已安装Pillow、NumPy的运行时，路径按实际情况填写。

```bash
python scripts/grid_upscale.py prepare --source /absolute/input.jpg --scale 6 --work /absolute/work/upscale
```

默认4行4列，`--rows` / `--cols` 可改。`--context` 指原图像素，默认最小核心边长的约19%。裁图在原图范围内取上下文，输出 `r1_c1_source.png` 等，以及 `manifest.json`。核心边界共享同一套取整规则，非整除尺寸不会丢行、重行。透明源alpha单独保留，最终按原始alpha放大恢复透明度。

对每个source先查看，再分别用内置image_gen修复。将选定结果复制为同目录下 `r1_c1_ai.png` 等。保持裁图长宽比；实际输出大小由工具决定，不能靠提示词假设模型返回了指定像素数。明显构图漂移应重做；脚本对超过2%的长宽比变化会报错。

```bash
python scripts/grid_upscale.py assemble --work /absolute/work/upscale --output /absolute/outputs/photo_6x
```

在目标尺寸内融合，工作画布最长边默认8192，使用磁盘映射降低累积数组内存需求。超出工作上限时，先生成完整目标画布，再应用需要精确保留的细节。`--working-max-edge` 可根据资源调整。脚本报告目标像素数、基础画布内存和磁盘空间。每块从同一连续画布按全局坐标采样，避免独立插值造成边界相位不一致。

输出 `<前缀>.png`、不透明图的 `<前缀>.jpg`、`<前缀>_preview.jpg`、`<前缀>_report.json`；工作目录保存目标尺寸图块、融合工作图和QA裁图。文件已存在会报错，使用新的前缀，避免覆盖已确认版本。

## 配准、选缝与色调

- 保留模型返回的原始文件。以原图确认整体位移、比例和局部轮廓。将需要配准的块直接变换到最终像素网格，配准后复查眉睫、耳轮、手指和字线，避免几何校正拉扯细线。可用下方的 `register-tile`，也可提交已验证的对齐图。要用对齐图拼底图时，每块保存为 `<id>_aligned.png`，并用 `--aligned-dir` 指定目录。原始 `<id>_ai.png` 继续用于记录模型输出尺寸。
- 默认仅在各条接缝两侧小范围过渡，半径 `--feather 7` 以原图像素计，受共享重叠范围限制。上下文裁得宽可提供定位信息，接缝无需混合整段重叠区。高反差处尽量让同一清晰块完整覆盖，羽化放到暗布等低纹理区域。需要改接缝位置时用 `--seams` 传入下述控制点，或以末级回贴覆盖主体和接缝附近。
- 色调匹配默认关闭。确有色差时可用 `--tone-strength`（0 至 1），脚本只施加平滑且有幅度上限的低频颜色偏移。禁止混合低分辨率原图与AI块的轮廓、局部亮暗边或纹理。把原图边缘混回清晰块会叠加稍有错位的轮廓，即使接缝之外也会出现软边、亮边和双影。

`--seams` 的坐标为EXIF转正后的原图像素。每个数组对应从左到右或从上到下的一条内部接缝，`null` 沿用名义宫格线。竖缝控制点写 `[y, x]`，横缝写 `[x, y]`。沿接缝方向递增，控制点之间线性连接，端点外沿用端点位置。路线要留在相邻块的共享重叠内。以下以 300 × 300、2 × 2 图像为例。

```json
{
  "vertical": [[[0, 151], [135, 156], [300, 149]]],
  "horizontal": [null]
}
```

```bash
python scripts/grid_upscale.py assemble --work /absolute/work/upscale \
  --aligned-dir /absolute/work/upscale/aligned --seams /absolute/work/upscale/seams.json \
  --detail-patches /absolute/work/upscale/detail-patches.json \
  --qa /absolute/work/upscale/qa.json --output /absolute/outputs/photo_restitched
```

## 局部修补

修补参考包含完整手掌、手腕、所有可见手指及接触对象。生成后目视追踪结构，选择合格轮次，制作白修复/黑保护的灰度蒙版（可羽化）。蒙版与修补图须同尺寸。

`--repairs /absolute/repairs.json` 按顺序应用局部修补。坐标全部是**EXIF转正后原图坐标**，记录到最终报告；路径相对repairs.json所在目录解析。示例：

```json
[
  {
    "id": "ear-hand-round-2",
    "image": "ear-hand-approved.png",
    "mask": "ear-hand-mask.png",
    "box": [768, 544, 1152, 928],
    "protected_boxes": [[1005, 600, 1105, 700]]
  }
]
```

box与生成参考裁图精确对应。protected_boxes例如脸部，修补前后像素哈希不一致就报错；保护框不能与实际蒙版羽化区重叠。全部修补完成后再导出、再检查，不能只提供独立修补样张。

## 清晰块的最终尺寸回贴

对比独立结果、仅配准结果和重新打开的成品PNG。若仅配准的结果仍清楚，定位造成损失的色调处理、原图回混或接缝，再复用该清晰块。脸、耳轮、领口、手、字线或图案的完整结构放在不透明白色核心。白色样本直接取自仅配准（几何变换）的清晰块，外围仅在低纹理处羽化。若没有单块同时覆盖相邻结构，可用不同块分别保护完整结构，让它们在中间的暗部衔接，例如在人脸和米色领口之间的黑色针织处走缝。仍缺完整可信的结构才生成补充裁图。

可选用已装OpenCV的Python将模型块一次配准到最终像素网格。如下命令会返回该块的原图坐标 `box`、最终坐标 `target_box` 和贴片尺寸。也可以用手动配准的贴片。任何自动配准结果都要和原图核对结构。变形或语义漂移明显时，换一块或重修更完整的上下文。

```bash
python scripts/grid_upscale.py register-tile --work /absolute/work/upscale --tile r2_c2 \
  --output /absolute/work/upscale/pattern-aligned.png
```

制作与对齐PNG逐像素同尺寸的灰度蒙版。白色255保留整块RGB，黑色0保留底图，灰色仅用于周边过渡。以下是 `detail-patches.json` 示例。坐标为EXIF转正后原图坐标，`box` 覆盖整张对齐贴片，`preserve_boxes` 取核心内最能判断清晰度的小区域，路径相对JSON文件解析。

```json
[
  {
    "id": "pattern",
    "image": "pattern-aligned.png",
    "mask": "pattern-mask.png",
    "box": [150, 100, 400, 460],
    "preserve_boxes": [[210, 150, 260, 200], [270, 280, 320, 330]]
  }
]
```

```bash
python scripts/grid_upscale.py assemble --work /absolute/work/upscale \
  --detail-patches /absolute/work/upscale/detail-patches.json \
  --output /absolute/outputs/photo_6x_restitched
```

脚本在末级缩放后应用贴片。核心样本必须完全落在纯白蒙版内，重新打开的成品PNG必须与对齐图块的样本RGB逐像素一致。用工作目录 `qa/` 中的左单块右成品对图检查清晰度，并检查紧邻蒙版外围的成品裁图。多个贴片重叠时保留各自需要验收的核心。

## 最终原尺寸局部检查

`--qa /absolute/qa.json` 指定主体QA框（原图坐标），脚本从**最终保存的PNG**直接裁出，不缩放：

```json
[
  {"id": "whole-ear-hand", "box": [800, 620, 1020, 850]},
  {"id": "extended-hand", "box": [1540, 576, 1824, 824]}
]
```

未提供qa时只有自动边界裁图；有人时还须补充脸和完整手的框。QA裁图生成成功不代表内容合理，代理必须实际查看。另存提示词记录和目视结论，说明具体剩余问题。

伪影检查覆盖高反差主体边缘、全部可见手部、每条拼缝和局部修补边缘，同时抽查块内。自动接缝裁图沿实际配置的接缝取样，复杂轮廓需另加 `--qa` 检查框。裁图过大被查看器缩小时继续裁小，按最终像素倍率追踪轮廓。找到鬼影、亮边或模糊后，保留同坐标的修前修后对比并检查周边过渡。报告记录实查区域和剩余问题。
