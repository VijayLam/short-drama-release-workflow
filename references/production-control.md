# 生产控制与证据合同

## 快速执行优先规则

- 本文件的字段细节不得拖延交付。单次任务最多 3600 秒；规划不超过 300 秒；每集验收通过后立即落盘，900 秒只作进度检查。
- episode 并行度使用当前 Codex 会话实际可用 agent 槽位；worker 各写独立 episode stage，协调者合并 registry/manifest。单集完成后立即执行本集验收并落盘，不等待900秒检查点；900秒仅供进度检查，3600秒硬截止由协调者有界等待并中断活动 worker。单集失败只阻塞该集，最多重试一次。
- 2700 秒后不启动全剧 ASR/OCR；3000 秒停止派发新 episode；3300 秒只处理尚未完成集的验收和收尾；3600 秒终止 worker 与本地子进程，交付已验收内容并标记“部分完成”。每次工具返回后核对时钟，每次等待不超过 30 秒；不能只把截止时间写进 manifest 而不实际停机。
- 以首次记录的 `started_at` 计算绝对预算；状态询问、上下文恢复和下一批续做不重置原任务时钟。派发、等待和工具返回后都核对剩余时间；截止后实际中断仍运行的 worker/子进程，不允许只改状态字段。
- 提取器把最终图的 PTS 回执直接写入 episode 结果；不另存逐图 sidecar、预览或人工审计文档。源 SHA256 每个视频只计算一次并传给提取命令；不重复计算图片哈希。
- 人物单人、清晰度、身份、场景可辨认、脚本与引用质量标准不变；不合格包不得交付。全剧完整状态必须等全部集扫描和角色反查完成后才能标记。

## 运行状态

本 Skill 的 run_id 标识一个用户任务；manifest 必须记录 script_mode（source_extraction 或 creative_adaptation）。续跑沿用源指纹与规则版本匹配的已验证结果；不为单张图片、脚本或局部修复建立重复运行目录和审核文件。

每次运行必须有唯一 \`run_id\`，并且只允许按以下状态前进：

\`\`\`text
DISCOVERED
→ INDEXED
→ TRANSCRIBED
→ FACTS_READY
→ CHARACTER_GATE
→ ASSET_GATE
→ SCRIPT_GATE
→ PACKAGE_STAGED
→ VERIFIED
→ CURRENT
→ PARTIAL_CURRENT
\`\`\`

失败状态必须保留：

\`\`\`text
SOURCE_INVALID
DUPLICATE_EPISODE
ASR_FAILED
ANALYSIS_FAILED
IDENTITY_CONFLICT
ASSET_QUALITY_FAILED
SCRIPT_SCHEMA_FAILED
PACKAGE_INCOMPLETE
VERIFY_FAILED
\`\`\`

失败状态不能被“文件存在”覆盖，也不能被自动改写成“无合格素材”。

## 输入门禁

正式输出路径必须通过 `scripts/path_guard.py`：它可以是用户在当前任务明确提供的任意源目录内子目录；未提供时才使用源目录下的 `二次创作发行/`。正式人物图、场景图和脚本不得写到源目录之外；临时预览只能写入源目录 `.short-drama-cache/` 或系统临时目录，不能被生成清单引用。

正式分集选择器必须：

- 默认只扫描源目录直属视频；
- 子目录只有在显式参数开启后才扫描；
- 每个文件必须能解析唯一集数；
- 重复集数直接阻断；
- 无法读取、无视频流、元数据不完整的视频进入失败清单；
- 缺集、额外集和测试片段不得静默混入正式发行；
- 符号链接默认排除；
- 源目录、缓存目录和输出目录必须明确分开。

输入清单至少写入：

\`\`\`text
source
scan_mode
episode_key
relative_path
size
mtime_ns
sha256
duration
width
height
fps
readable
status
errors
\`\`\`

## 原始证据与运行回执

- 角色和剧情事实必须能回到源视频的具体集数与时间码；媒体流、时长、尺寸和帧时间由源文件及 `ffprobe` 读取。已有缓存只有在源 SHA256、文件状态和规则版本相符时可复用。
- 视觉样帧/OCR 缓存逐项绑定 `episode_key`、当前源 SHA256、采样秒数、实际 PTS/time_base 和图像路径。缺任一映射、源指纹不符或样帧与当前源视频复核不一致时，该缓存只作定位提示；从当前源 MP4 重新生成该集 1fps 联系表。正式候选一律从当前源视频按选定时间重新抽取并目视确认。
- 原片文字必须标明来源类型：`embedded_subtitle`、`burned_caption_ocr`、`asr_draft` 或 `audio_human_verified`。OCR 识别画面文字不等于听到对白；OCR 空结果也不证明无对白。字幕 OCR 帧占比不能当作对白覆盖率。
- source_extraction 模式下，每集脚本记录区分原声已核实句、字幕轨文字、烧录字幕 OCR 和 ASR 草稿。未经音轨核验不得标完整原声；OCR 与 ASR 冲突时并列保存并标记待核，不合并、不润色。
- 默认不运行 ASR。只有具体集缺字幕、字幕识别不清或用户明确要求完整原声转写时才运行。`scripts/run_asr_batch.py` 强制一次一个 `--episode`、`--workers 1`，单集硬超时最多120秒；缺少集号、传入多集或并发数大于1会在访问模型前拒绝。ASR 超时不重试，记录未核时间窗后继续其他工作；任何一次调用都不能覆盖或重跑全剧。
- `ffprobe` 可枚举媒体流、帧和字幕信息；不要为少量截图默认做整集 `-show_frames` 扫描。FFmpeg 输入侧 `-ss` 会先定位到附近 seek point；`-accurate_seek` 会解码并丢弃到目标位置，因此最终图必须校验实际 PTS/time_base，不能用请求时间冒充真实帧时间。
- macOS Vision 每次运行前查询当前系统支持的识别语言，选择简体/繁体中文及可用英语；无中文识别能力时阻塞 OCR，不得生成 `text_free=true`。其他 OCR 引擎也须在回执中列出实际语言。OCR 结果用于发现画面文字，不作“绝对无字”证明；识别结果为空仍须对正式图片原尺寸目视确认。
- 只在正式输出目录同级隐藏目录 `<输出目录父目录>/.short-drama-cache/release-workflow/<输出目录名>/run_manifest.json` 记录：模式、源清单指纹、开始/截止/结束时间、实际关键路径总用时、逐阶段真实起止区间和墙钟秒数、逐集状态、源集数、已交付/阻塞/未扫描集、实际并行峰值、字幕/OCR/ASR 证据状态、人物/场景图片数和主要阻塞原因。并行阶段允许重叠；记录起止区间，不能把阶段秒数相加冒充总耗时。未运行阶段可写 `null`；已运行阶段必须有实测时间，禁止留 `null` 或按经验补数。
- 对 Skill 或工具改版，用同一集真实视频、同一交付合同比较改版前后的整集总耗时及阶段耗时。合成样片、单帧抽取、manifest 建立只能作为对应子步骤的基准，不能外推成30集端到端速度。
- 把机器可验证和必须人工判断的项目分开：机器检查源 PTS/time_base、原始和最终像素尺寸、裁切坐标、OCR 结果、文件引用和脚本时间轴；人工只检查最终入选图的身份、单人边界、脸部/动作清晰度、场景作用，以及脚本与源事实是否混淆。不得为未交付候选保存审计档案。
- 原片提取图片必须作为真实文件交付：每个已确认出镜角色至少有一张通过单人、清晰、无字复核的原片图；每个可辨认场景至少有一张无字、空间可辨的原片图；优先无人宽景，没有适用空镜时允许人物不遮挡环境的宽景，并在 Word 注明仅参考环境、忽略图中人物。只有名单、联系表、空目录或“找不到”一句话都不算图片交付；无合格原片帧时标明检查范围和具体失败原因，并将对应资产状态设为阻塞。
- `source_extraction` 完整验收逐集核对“可辨认出镜角色 → 人物图片文件”和“可辨认地点 → 场景图片文件”；同一角色全剧不超过 5 张，跨集先核实身份再复用或追加。任一角色无图、场景目录为空、图片不可读/模糊/带可读文字、PTS 不可追溯时，该集不能标为完整。
- 原片像素可做自定义矩形裁切以隔离单人或无字场景；裁切外像素不得改写，禁止擦字、补画、锐化、放大或生成内容。人物裁切保留完整脸和目标动作，场景裁切保留可识别地点与至少一个空间关系线索；登记源尺寸和裁切坐标，清晰度按最终像素验收。
- 工具依据：[`ffprobe`](https://ffmpeg.org/ffprobe.html) 和 [FFmpeg seek](https://ffmpeg.org/ffmpeg.html) 用于读取媒体与验证帧时间；Apple Vision 的 [支持语言查询](https://developer.apple.com/documentation/vision/vnrecognizetextrequest/supportedrecognitionlanguages()) 和 [文本识别请求](https://developer.apple.com/documentation/vision/vnrecognizetextrequest) 用于筛查最终图片文字，识别结果仍需原尺寸目视确认。

## 依赖指纹

只保存一份运行记录，使用实际时间戳汇总本次源文件、规则版本、已交付集、阻塞原因、耗时和状态：

\`\`\`text
run_id
started_at
absolute_deadline_at
finished_at
source_files
source_sha256_once_per_file
rule_versions
actual_peak_parallel_workers
stage_wall_seconds: input_manifest, role_scene_coverage, asset_extract_ocr, script, validation
candidate_target_count
fallback_attempt_count
delivered_episodes
blocked_episodes_and_reasons
validation_status
delivery_status
\`\`\`

各阶段用阶段起止时间记录墙钟秒数；并行阶段可以重叠，不把 worker 秒数累加冒充总时长。无计时依据写 `null`，禁止按经验拆分总耗时。
每集 `episode_result.json` 同时记录该集的起止时间、同名阶段耗时、截图目标/替补数、出镜人物集合、最终图片验收和通过/阻塞原因；协调者用实际记录汇总，不重复保存逐图审核台账。

脚本模板变更只重生成脚本及其下游包；图像规则变更只重做候选、资产和引用包；源视频变更只重跑受影响集及依赖闭包。未变化集必须复用已验证结果。

运行开始前必须先执行 `plan_run.py`。`noop` 表示所有依赖指纹与已验证输出一致，禁止进入模型阶段；`incremental` 必须列出变化集和依赖闭包；`full` 只允许在没有可用已验证输出或证据缺失时使用。计划结果进入 `run_manifest`，用于解释本次为何没有或只做了少量工作。

正式包还必须保存 `delivery_fingerprint`。快速路径复算该指纹；缺少、变化或包文件缺失时，状态只能是 `verify_required` 或 `rebuild_required`，不能把旧图片或旧脚本当作已验证结果。

## 人物身份门禁

原片角色盘点独立于新脚本出镜名单。每集记录实际出镜人物和疑似新人物；角色表随已处理集数递增。人物身份或图片未通过时只阻塞涉及该人物的集，不能阻塞其他合格集。全剧完成时只做一次角色与出现集数反查。

人物图只保存在对应集目录；角色表记录跨集图片来源，复用时将同一已验收图片复制到对应集目录，不重新抽帧。每个已确认角色先保留 1 张清晰单人代表图；只有脚本需要不同服装、场景或动作参考时才增加，最多 5 张。不设正脸、全身、动作的固定槽位。

人物状态只允许按证据转换：

\`\`\`text
候选 → 待核验 → 已确认
候选 → 待核验 → 无合格单人物图
\`\`\`

\`待核验\` 不得自动降级为 \`无合格单人物图\`。如果首选和唯一替补都不合格，只记录角色、集数、时间和简短原因；不保留失败候选图或逐图排除台账。

已确认人物必须有：

- 身份依据；
- 单人物清晰图；
- 文件名绑定；
- 审核记录；
- 源视频时间点；
- 与输入 manifest 中源视频记录的引用。

## 图片审核证据

人物/场景角色清单只记录最终图片路径、集数、实际时间码和人工检查结论。提取器把真实 PTS 回执附在 episode 结果中：

\`\`\`text
source_sha256_reference
episode_key
requested_clip_seconds
source_time_base
actual_pts_ticks
timecode
output_file
image_dimensions
visual_review_status
\`\`\`

不建立逐帧 PTS/time_base 索引。把本集最终选中的时间点一次提交给 extract_selected_frames.py，它仅 seek 并解码目标附近 GOP，回报实际 PTS/time_base 与时间偏差。偏差超过0.25秒时拒收。提取器复用输入 manifest 的 SHA256、size、mtime_ns；不生成每图预览、sidecar 或图片哈希。

人物图必须通过单人物、脸部清晰、动作范围完整和身份一致检查；场景图必须看清地点、空间关系或关键道具；优先无人，若有人则人物不得遮挡环境且 Word 必须说明仅参考环境、忽略图中人物。未通过只阻塞相关单集。

## 原片记录合同

该合同只用于 source_extraction 模式。每集文件夹直接平铺人物图片、场景图片和 `第NN集_剧情脚本.docx`；正式输出目录只包含逐集文件夹。DOCX 固定含“出场人物、场景描述、本集完整剧情”三部分，其中剧情用一段话概括本集事件和各角色走向。内部 episode 记录另外包含源文件路径、时长、文本来源、时间码、说话人证据/待确认状态、动作节点、出镜人物、图片路径和未覆盖项，保存在正式输出目录同级的隐藏状态目录，不进入用户可见交付。图片登记保留实际 PTS、time_base、原始宽高和目视结果。OCR 采样时间必须标为“识别到该画面文字的帧时间”，不得声称是字幕起止时间；不能凭字幕补动作或推断说话人。

脚本覆盖状态分别使用：`caption_text_only`、`asr_draft`、`audio_human_verified`、`partial`。只有全部要求的对白时间段均有音频或嵌入字幕证据并完成必要核对，才可标为完整；只有 OCR 字幕的集必须保持字幕记录/部分状态。没有通过质量门槛的场景图应记录检查范围和原因，并阻塞该地点图片验收；不得以空场景目录、多人镜头或带字画面替代。

### 原片提取验收器合同

原片提取使用 `scripts/publish_source_episode.py <源路径> <审核计划.json> --prepare` 生成本集候选审核记录，再由执行者核对实际姓名、剧情和图像，完成后调用同一脚本发布。每集发布后运行 `scripts/validate_source_extraction.py <源目录> --output <源目录内输出目录> --json`；部分交付验收增加 `--partial`。验收器只读取源目录隐藏缓存中的输入清单，以及输出目录隐藏缓存中的注册表/运行清单，再检查脚本和最终图片；不扫描视频，也不再次运行 OCR/ASR。正式根目录和单集目录任何额外可见交付项都会导致验收失败。

- 输入清单使用 `<源目录>/.short-drama-cache/manifest.json`；输入清单与运行清单都保存同一个排序后的 `episode_key + SHA256` 指纹 `source_manifest_sha256`，每集盘点和每张图片都保存对应的 `source_sha256`。
- `人物角色注册表.json` 必须含 `episode_inventory`、`characters`、`scene_assets` 和 `lead_roles`，保存到正式输出目录同级隐藏目录 `<输出目录父目录>/.short-drama-cache/release-workflow/<输出目录名>/`。每集记录源 SHA、状态、实际出镜人物、实际地点、Word 脚本相对路径及 `text_status`。角色的 `assets` 只列全剧1—5张不同的已验收代表图；`episode_assets` 按集映射本集目录中的图片副本，副本 SHA256 必须与对应代表图一致，复用不重复抽帧。角色还记录姓名/候选编号、性别、叙事分类、身份状态、逐集 `appearances` 和逐图 `asset_evidence`；注册表出镜集数必须与每集 `visible_characters` 双向一致。场景记录含 `scene_id` 和对应集目录内的逐图证据。`lead_roles` 依原片实际剧情登记。单主角、多位同类主角、群像或没有可判定的性别主角都可成立；不得为同时填满 `female_lead` 与 `male_lead` 而猜人。若采用这两个字段，不存在的栏位可省略或以有证据的 `not_applicable` 表示。仅凭丈夫/妻子等亲属关系不能定主角。
- `人物角色注册表.json` 记录已确认主角的姓名、性别、主线角色分类、证据集数/时间/原文、对应的分集图片路径或“缺图/未核验”状态；不能只写视觉暂称或生成器内部字段。它是内部验收状态，不能作为可见交付物输出。
- 每张图片证据至少有 `file`、`episode_key`、`source_sha256`、`requested_seconds`、真实 `actual_pts_ticks`、`time_base`、实际 `image_dimensions`、中文 OCR 语言与结果、人工清晰度和用途结论；人物必须有 `single_person=true`，场景必须有 `environment_clear=true` 和布尔型 `scene_empty`。允许 `scene_empty=false`，但 Word 场景条目必须写“仅参考环境，忽略图中人物，人物以独立人物图为准”。裁切图另登记源尺寸和裁切坐标。
- 正式逐集目录只平铺人物 PNG、场景 PNG 和 `第NN集_剧情脚本.docx`，不建人物/场景子目录。原片提取 DOCX 固定含“出场人物、场景描述、本集完整剧情”三部分。图片为真实文件，逐集引用必须与目录文件对应。
- `scripts/publish_source_episode.py` 提供逐集发布：`--prepare` 对已选择的少量时间点批量精确抽帧、按需保守裁切、对最终候选一次批量中文 OCR，并将记录放入隐藏缓存；审核通过后普通模式写 Word、合并内部状态并发布单集。失败时清理暂存，不触碰源视频或已有单集。独立集可并行 prepare；共享人物表与正式发布由一个协调者串行合并，避免资产重复和覆盖。
- 隐藏的 `run_manifest.json` 记录 `started_at`、`deadline_at`、`finished_at`、`hard_limit_seconds`、`actual_elapsed_seconds`、完整 `episode_status` 和 `stage_events`。必需计时阶段为 `input_manifest`、`role_scene_coverage`、`asset_extract_ocr`、`script`、`validation`；ASR 可选。每个已运行阶段必须有起止时间和实测 `wall_seconds`。生成清单与源清单也放在同一隐藏状态目录。
- `episode_status` 覆盖输入清单全部集，值为 `complete`、`partial`、`blocked` 或 `unscanned`；`delivered_episodes` 只列通过本集人物、场景、脚本和来源证据检查的集。角色/地点漏图、图片不合格、源指纹不符、PTS/time_base 缺失或脚本空缺会阻塞对应集。
- 已确认的主角姓名必须能回溯到原片身份卡、演职员信息或明确人物对白；身份字卡与截图没有直接对应证据时，禁止把现有泛化图片改名冒充主角素材。单主角、多位同类主角、群像或无可判定男女主均允许，不能为填男女主栏位而猜测。已确认姓名但缺少干净单人图的主角不能通过完整验收。
- 不带 `--partial` 时，仅全剧完整通过返回 `passed/0`。带 `--partial` 时，至少一集通过本集门槛才返回 `partial_passed/0`；无可交付集仍返回 `blocked/2`。部分状态退出码为0不等于全剧完成。

## 创作脚本结构门禁

本节只适用于 creative_adaptation 模式。

将一键复制提示词写入 `第NN集_剧情脚本.docx`。每个镜头必须有：

- 起止时间；
- 景别、焦段或机位；
- 出镜人物；
- 人物图片；
- 场景图片或明确无合格场景图；
- 站位和移动轨迹；
- 手部动作；
- 面部和神态变化；
- 台词、字幕、旁白；
- BGM、环境声和动作音；
- 入帧和尾帧；
- 下一镜头承接；
- 禁止项。

每个脚本按生成清单的 `script_contract` 验收；默认总时长30秒、15秒分段、8—12个镜头。用户指定其他值时使用清单中的合同值，连续性和内容质量要求不变：

- 镜头数在 `min_shots`—`max_shots` 范围内；
- 从0.0秒到 `total_duration_seconds` 连续覆盖，无空档或重叠；
- 在 `segment_boundary_seconds` 有前后段承接；
- 至少 3 次立场或权力变化；
- 至少 2 次信息或情绪转折；
- 至少 1 个动作/道具/口误/表情证据；
- 至少 1 个动作或关系后果；
- 至少 1 个讨论问题和未解决尾帧问题。

## 发行切换

每集独立产出到自己的暂存目录；该集完成后立即运行本集验收，通过即原子移入正式目录。失败只阻塞本集，最多重验一次。全局验收只核对集数、人物和状态覆盖，不等待全剧结束，也不重验已通过集。

```text
单集并行/顺序产出 → 本集验收 → 通过即写入正式目录
→ 最后核对全局覆盖与未完成项
```

`--partial` 用于截止时验收仍在暂存区的单集；它不应成为已通过集延迟落盘的前置条件。达到 3600 秒上限后停止新增处理并交付已经通过的集。
## 运行审计

每次运行只记录：

- 成功集；
- 失败集；
- 未交付集及原因；
- 总耗时；
- 最终验收状态。

普通短剧运行只写本地磁盘。GitHub 只用于用户明确要求的 Skill 修改发布，不能上传源视频、截图、缓存、注册表或运行凭证。
