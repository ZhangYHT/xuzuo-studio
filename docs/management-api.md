# 管理接口契约

本文件描述当前工作台源码接口，更新于 2026 年 11 月 20 日。发行、真实投稿和内网联动的验收结果分别记录在对应版本的验证目录。

## 通用约定

桌面版以单个可信 Windows 用户的本机环境为使用边界。同机能访问此回环服务的进程可以读工作区并取得写入令牌。该令牌配合 Host、Origin 和浏览器跨站请求标记防止网页跨站写入。需要隔离不可信本机用户的环境，应给工作台独立的系统运行环境。

启动器按工作区加锁，并校验健康检查与本轮启动的 `instance_id`。桌面会话发送 `X-Workspace-Instance`，实例变化时服务返回 409。Windows 首选端口被占用时改用可用端口。同一工作区已有无界面实例时，打开桌面会先询问是否正常结束原服务。

变更使用 POST 或 PATCH，JSON 与原有 X-Workspace-Token。成功返回 `{ok:true,...}`。失败返回 `{error,code,field?}`，冲突 409、无记录 404、字段错误 422。变更带 `expected_revision`；旧接口的 `revision` 同样识别。

POST与PATCH先校验本机Host、Origin及X-Workspace-Token，再按Content-Length完整读取并缓存本次请求体，上限为250 MiB加1 MiB封装开销。JSON与multipart解析复用同一份字节，缓存每次请求重置。短请求体、非法或超限长度、重复Content-Length和当前未支持的Transfer-Encoding返回400，业务变更须等完整请求体接收后才执行。未通过鉴权的请求直接拒绝。允许空体的旧入口保留原有语义，`POST /api/tasks/schedule` 空体仍返回410。JSON请求体须非空且解析为对象，multipart仍校验格式、边界及文件限制。

GET /api/state 保持 accounts、drafts、tasks、receipts、settings；默认不含已回收对象。trash 内含 accounts、drafts、tasks、receipts 和 folders 数组。每次整夹回收仅在 folders 增加一条根记录，带 folders、works 两份成员清单和 folder_count、work_count。trash.drafts 保留成员原稿供历史查看。回收站计数及全选须排除带 folder_trash_root_id 的原稿，成员随根一起恢复。executor 返回 available、message、enabled、channel、last_error；integration 返回无凭据配置、授权账号及通知状态；version 为程序版本。每个对象包含 revision、trashed_at、allowed_actions。drafts 另含 locked、lock_task_id、lock_reason；tasks 保留 revision 表示内容版本，control_revision 表示计划修订，变更传 expected_revision=control_revision。receipts 包含 attachments_revision，附件操作使用 expected_attachments_revision。

账号 status 为 active 或 disabled。任务 status 为 ready、running、paused、expired、reconciling、submitting、unknown、cancelling、cancelled、recorded；除 cancelled、recorded 外均为活动计划并锁定作品。历史任务和回执含 account_name，账号改名不改历史名。回收对象恢复后保留原状态，不自动恢复计划。回执增加 submission_complete、receipt_complete、evidence_complete、missing、delivery_source；投稿提交已受理即算回执完成，不等待公开。人工登记表达用户手动确认并明确 manual 来源，不能伪装成平台自动核验。附件是否齐全独立显示，补图不会重新发布。delivery_ready 为 receipt_complete 的兼容别名。

原生作品、账号、绑定与回执的“载入已保存版本”共用读取保护。读取后发生新输入、修改请求或窗口关闭时，迟到结果丢弃。读取不结算任何保存、恢复或回收意图，响应不明的修改继续按原内容与幂等键核对。用户明确放弃输入后，有效的最新读取正常载入。搜索支持裸话题、半角和全角井号前缀，标题、正文与账号的字面搜索保持兼容。

## 作品

- POST /api/v2/works 创建作品。可选的手填标题 `title` 默认留空，草稿最多保存 200 个字符。旧请求可以使用 `platform_title` 指定同一标题。若两个字段都有值且不同，该行返回 `title_conflict`。其余字段包括 body、tags、account_id、music_category（默认卡点，投稿时分类内随机选曲）、publication、kind、asset_ids。无素材可以保存，入队前须补齐。tags 接受文本或字符串数组。
- PATCH /api/v2/works/{id} 修改，expected_revision 必填。已有素材的作品固定素材集合和 kind，更换、增删或改类型返回 `409 work_media_readonly`。asset_ids 或 asset_order 可提交同组素材的合法排列，顺序变化提升作品修订号。活动计划锁同样约束重排，须先取消关联计划。已保存但尚无素材的作品可以首次补齐已登记素材，成功保存后适用固定规则。文案、话题、音乐、账号和公开日期仍按原有版本及活动计划锁校验编辑。
- POST /api/v2/media multipart 上传素材，返回 assets 数组。服务按文件内容识别格式并生成媒体元数据，保存作品时引用返回的素材 ID。
- POST /api/v2/works/{id}/copy 返回 id；复制文案与素材引用，清除发布关系。
- POST /api/v2/works/merge 接受 `items`、`changes`、`asset_ids` 和 `idempotency_key`。至少选择两条未锁定的图文。新作品默认沿用首条标题，可通过 `changes.title` 修改。正文或标签不同时，通过 `changes` 指明采用的内容。不同音乐分类需显式提交 `changes.music_category`，发布时从该分类随机选曲。每次合并均须提交重新选择的 `changes.publication`，其值为 `{"mode":"immediate"}` 或 `{"mode":"platform_scheduled","date":"YYYY-MM-DD"}`。定时日期须在平台当前可选范围内。图片 ID 须按最终顺序覆盖全部去重图片。来源作品保留。版本或锁校验失败会取消本次创建。重复同键同参数返回同一份新作品。
- POST /api/v2/works/{id}/trash、/restore，带 expected_revision。活动计划存在时禁止回收。
- POST /api/v2/works/{id}/save-and-queue：{expected_revision,idempotency_key,changes:{上述可编辑字段}}。一个事务保存并生成任务，返回 id(task)、work_id、revision。非空 planned_at 返回 410 local_schedule_removed。需要预约时在 changes.publication 提交抖音公开日期。重复同键同参数返回原结果，不同参数 409。

保存并入队、旧作品编辑接口、批量预览和批量应用均执行相同的素材集合与类型校验。新建、导入及合并在创建作品时确定素材，之后可调整同组图片顺序，复制作品引用原素材并适用相同规则。

0.4.19原生编辑器只保存作品内容，账号对应关系在发布安排中显式选择。编辑器锁定时通过“查看关联计划”前往计划页处理取消。原生批量编辑及合并结果不主动设置旧account_id，表格account_name仅作为来源参考展示；旧HTTP字段及原子save-and-queue接口继续兼容既有调用。

## 账号

- POST /api/v2/accounts 创建，name、note。
- PATCH /api/v2/accounts/{id}，{expected_revision,note?,status?}。昵称由已核验的抖音登录信息同步。旧客户端携带原 name 值可兼容，不同值返回 account_name_readonly。
- GET /api/v2/accounts/{id}/avatar 返回该账号已核验的公开头像图片。账号未提供可用头像时返回 avatar_unavailable，界面显示默认头像。accounts 的 name 展示抖音昵称，identity.handle 区分同名账号，avatar_url 提供头像版本依据。
- POST /api/v2/accounts/{id}/trash、/restore，expected_revision。停用或回收同事务暂停 ready/expired 计划，已进入提交的不伪装成暂停；恢复不恢复计划。
- POST /api/v2/accounts/{id}/open 保留原浏览器打开语义；不能视为认证完成。
- POST /api/v2/accounts/{id}/open-homepage 使用已核验的 sec_uid，或登录核验身份中的数字 uid，构造固定的 `https://www.douyin.com/user/{公开ID}`。缺少可靠标识时返回 `409 account_public_identity_missing`，提示重新核验账号。
- POST /api/v2/accounts/{id}/open-creator 打开固定的 `https://creator.douyin.com/creator-micro/home`。

这两个入口接受空 JSON 或可选 idempotency_key，成功返回 `{ok:true,message}`，无需 expected_revision。额外网址或页面参数返回 `422 invalid_destination`。停用账号可以打开页面，已回收或不存在的账号返回404。

导航复用该账号的原 Chrome 档案。已有 CDP 连接须唯一对应一个浏览器上下文，固定目的 URL 已有标签页时直接切到该页，其余情况创建新标签页。缺少原档案返回 `409 account_profile_missing`，无法唯一识别上下文返回 `409 browser_ambiguous`，连接或打开失败返回 `409 browser_unavailable`。该账号正在发布或截图且没有可复用 CDP 连接时，以及原 Chrome 进程尚未提供可用连接时，返回 `409 browser_busy`。

## 计划

作品 `publication` 接受 `{mode:"immediate"}` 或 `{mode:"platform_scheduled",date:"YYYY-MM-DD",time?:"HH:MM"}`。`GET /api/state` 的 `platform_scheduling` 返回 timezone、now、min_at、max_at、min_date、max_date。保存预约、入队及开始上传时，平台可选时间为当前时间后两小时至十四天。历史预约过期后仍可编辑作品的其他字段，再次入队前须调整预约。

- 填写 `time` 时，计划、执行和回执使用同一个固定分钟。上传期间跨过两小时下限，执行器仍沿用该分钟。点击发布前会核对编辑页显示的日期、时间和控件有效状态。页面更改了分钟、控件无效或预约时间已过去时，执行器暂停，保留原记录供核查。
- 省略 `time` 时，执行器在已选日期内寻找可用分钟。未来日期取 12:00，当天从当前时间两小时后起选，上传过程中按需刷新。同一时刻只上传一条，观察到平台成功提示后记录提交。

- POST /api/v2/publication-plans 接受 `{work_id,expected_revision,idempotency_key}`，非空 planned_at 返回 `410 local_schedule_removed`。
- 显式目标接受account_id，批量安排按work_id与account_id逐项返回结果。新请求携带非空overrides中的title、platform_title、body、tags、music_name、music_category或publication返回`work_content_readonly`，提示先保存作品内容。None及空对象继续兼容，已保存请求按原幂等键返回历史结果。历史计划内容保持原确认快照。
- POST /api/v2/publication-plans/{id}/{pause,resume,cancel,trash,restore} 的 expected_revision 使用 control_revision。ready/paused/expired 可安全取消，submitting/unknown 取消变 reconciling 并继续锁定。活动计划不可回收，账号禁用或回收时不能恢复。修改公开日期需取消计划、编辑作品，再重新安排。
- 旧 schedule、reschedule、clear-schedule 和本机排期设置入口统一返回 `410 local_schedule_removed`，保持原数据。planned_at 字段保留历史值。升级会转换尚未开始且没有提交意图的旧本机计划，优先保留已有抖音预约日期，其余取原时间的北京时间日期，清除本机时间并撤销开始授权，记录变更前后审计。运行中、已提交意图和历史终态继续保留。
- POST /api/v2/publication-plans/{id}/resolve-not-submitted：`{expected_revision:control_revision,confirmed:true,note:"核对范围与未投稿结论的说明"}`。仅 unknown/reconciling 可用；明确确认与非空说明缺一不可。保存 manual 核对审计后转 cancelled 并解锁作品；不调用平台。已发现投稿的情况应登记已有作品回执，不能走“未提交”结论；无法确认时保留锁。allowed_actions 包含 resolve-not-submitted 时显示该入口。

## 批量修改

POST /api/v2/works/batch-preview 输入 `{items:[{id,expected_revision,changes?}],operations?:{字段:{mode,value?}}}`。items.changes 用于逐行标题或已经解析的 CSV/XLSX 映射、模板候选分配；候选分配在预览前固定。字段支持 title/platform_title/body/music_category/publication/account_id/tags，mode=keep/set/replace/clear，tags 另支持 append/remove（文本或数组）。返回 `{preview_id,items:[{id,ok,before?,after?,error?,code?}]}`，不保存作品。

POST /api/v2/works/batch-apply 输入 `{preview_id,idempotency_key}`，按条独立事务应用固定预览。返回 `{items:[{id,ok,revision?,error?,code?}],succeeded,failed}`。结果持久化，同键重试返回原逐项结果。修正失败项应创建新预览，不重放成功项。

POST /api/v2/title-mappings multipart 上传一份 CSV/XLSX，返回 `{rows:[{source,row_number,title?,body?,tags?,music_category?,account_name?,raw_text?,suggested_name?,warnings?,error?}]}`。表格须有素材来源和至少一列要修改的内容，可只改作品标题、文案、标签或音乐分类。旧表的指定曲目列会被忽略。省略的列保留原值，显式留空的话题将清空。账号列在原生批量编辑中仅供核对。前端按 source 对应作品后使用 batch-preview 和 batch-apply 保存。

“作品标题”“本地名称”“发布标题”“title”和“platform_title”均映射到可选的手填标题 `title`。省略标题列会保留原值，显式留空会清空原值。旧表并列提供多个标题时，仅一列有值或各列非空值相同，采用该值。非空值不同或草稿标题超过 200 个字符时，该行仅返回 `source`、`row_number` 和 `error`。其余行仍可独立预览、保存。标题留空时，界面用正文首个非空行或素材名帮助辨认作品。

新导入的文件名用于生成正文和话题。手填标题与正文或正文首个非空行相同时，仅发送正文和话题。两者内容不同或正文留空时，手填标题进入独立短标题框，正文和话题单独发送。实际填写的短标题最多 20 格，正文连同话题最多 1000 格，按 UTF-16 计数。

原生批量编辑显示表格账号名供参考，实际目标统一在发布安排勾选。模板不再提供`{账号}`，输入该变量时明确提示处理方式。模板的当前文件夹及来源路径映射规则保持一致。

HTTP失败写入现有launcher日志，仅记录状态码、方法、固定操作分类、固定错误类别及受限异常类型。请求正文、查询参数、原始路径、认证信息及错误消息不写入该诊断记录。导入预览、确认和放弃使用独立固定分类。该日志用于后续定位，旧偶发导入拒绝的根因仍未确定。

## 文件夹与回收站

作品库中的新建、改名、移动和整夹回收通过 POST /api/v2/library/organize 提交，expected_revision 取自 library.revision。回收整夹用 operation=remove_folder 和根 id，携带 idempotency_key。任一成员有活动计划或正在处理时整夹保留。

GET /api/v2/library-folders 列出有效文件夹，GET /api/v2/library-folders/{id} 可读取有效文件夹或回收根。对回收根使用其自身的 revision：POST /api/v2/library-folders/{id}/restore 恢复整个文件夹。原位置出现同名文件夹时返回 409，可先用 PATCH /api/v2/library-folders/{id} 提交 name、expected_revision、idempotency_key 给回收根改名，或在作品库重命名现有文件夹，再恢复。

## 回收站批量操作

原生回收站通过 `POST /api/v2/trash/restore` 恢复一组勾选记录，每项携带资源类型、ID 及当前修订号，结果逐项返回。永久删除先调用 `POST /api/v2/trash/purge-preview`，返回每条记录可删除的范围或保留原因，以及本次预览令牌。确认时向 `POST /api/v2/trash/purge` 传入令牌、明确确认和幂等键。若确认时任何已纳入删除范围的记录或文件引用发生变化，整批数据库变更回滚，需重新预览。删除后的文件清理沿用单条删除的可重试机制。

## 导入预览

POST /api/v2/imports multipart 默认一个文件一作品，返回 `{id,created_at,grouping:"file",groups:[{title,kind,file_ids:[],body,tags,source_names,raw_text,warnings}],files:[{id,name,source_path,source,file,size,mime,kind,validation,parsed,preview_url,...}],warnings:[]}`。GET /api/imports/{id}/files/{file_id} 读取暂存预览。POST /api/v2/imports/{id}/commit 接受 `{groups?,categories?,choices?}`。同一路径再次导入返回 409 import_source_conflict 和 details.conflicts。按返回的组索引提交 choices，每项带 id、revision 及 action：skip 表示跳过，media 只替换素材，media_and_copy 同时更新素材、正文、话题和音乐分类。已锁定的稿件只能跳过。每组可调整 title、body、tags 和 file_ids 顺序。来源及解析快照从服务端清单读取。返回 `{ids,count}`，响应丢失后重复确认同一预览会返回原 ID。更换分组重用已确认 preview_id 返回 409。POST /api/v2/imports/{id}/discard 接受 `{}`。旧 /api/import 及 Python Media 直接调用保留 folder 默认。文件异常时回滚，进程崩溃后对孤立永久文件的回收尚未实现。

从 0.4.27 起，静态 AVIF 转换后的文件返回 `source_format="avif"`、`detected_format="png"` 和 `mime="image/png"`。`name` 保留原文件名，`file`、`size`、`width`、`height` 描述供预览、投稿和回执使用的 PNG。ZIP 来源对象的 `category_path` 包含所在文件夹和压缩包的分类名。重名压缩包的分类按同一父目录内的导入顺序区分。

从 0.4.28 起，每个导入条目都有独立的素材 ID、磁盘文件和 `source_reference`。同名同内容也分别入库，如 `甲.zip/图文/封面.png` 和 `乙.zip/图文/封面.png`。在本机桌面导入时，上传部件通过百分号编码的 `X-Source-Path` 传递来源路径，序作把它保存为 `local_source_path`。该字段仅用于来源显示和查找，读取投稿素材仍使用工作台自己的副本。相同导入请求标识下改变本机来源会返回 409。共享回执包内的素材记录保留 `source_reference`，省去本机绝对路径。旧记录可用当时保存的包名和成员路径匹配。

## 回执与附件

- POST /api/v2/receipts：{task_id,submitted_at,status,url?,platform_publish_at?,note?}，手动登记来源；重复 task 走编辑需 expected_revision。requested_publish_date 由任务快照派生，不接受客户端覆盖。旧 published_at 与 submitted_at 作为历史提交时间兼容，二者同传以 submitted_at 为准。
- PATCH /api/v2/receipts/{id} 接受 `{expected_revision,url?,submitted_at?,platform_publish_at?,status?,note?}`。编辑回执文字，附件使用独立修订号。链接允许首次后补，非空须 HTTPS。有效 platform_post_id 或已保存的完整抖音作品链接一旦确定作品 ID，回执主体固定，换到其他作品、清除已有作品链接或改写该 ID 返回 `409 receipt_target_readonly`。原链接为空且已有平台 ID 时，可以保留空值并编辑备注，也可补录同 ID 的完整链接。提交时间、状态、备注及同 ID 的合法链接调整继续使用 expected_revision 校验。实际平台预约时间若有须与请求日期一致。status=submitted/reviewing/public/rejected/unavailable。
- POST /api/v2/receipts/{id}/attachments multipart，X-Attachments-Revision 头，返回 attachments_revision；只追加附件。
- PATCH /api/v2/receipts/{id}/attachments：{expected_attachments_revision,asset_ids:[最终有序截图ID]}，可删除及排序；不会修改文字或平台状态。
- POST /api/v2/receipts/{id}/trash、/restore，expected_revision。
- `POST /api/v3/receipts/trash` 批量回收本机发布记录。传入 `{operation_id,items:[{id,expected_revision}]}`，每次可处理 1 至 500 条。结果按输入顺序逐条返回。发布结果待核对、正在截图或采集联动中的记录会保留，并返回相应原因。相同操作标识和参数返回原结果。

同一 task 已有回执时，POST /api/v2/receipts 采用相同的主体固定规则。主体识别使用 `https://www.douyin.com/note/{18至20位ID}` 或 `https://www.douyin.com/video/{18至20位ID}` 形式的完整链接，无查询参数或片段。旧记录的作品类型缺失或错误时，仍可由此类链接确定固定主体。旧投稿 ID 格式无效而链接可明确作品时，合法编辑会按链接规范该 ID，沿用原 source 和 submission_evidence，并将旧值保存在回执变更审计中。

## 导出

GET /api/receipts/export 保持原 ZIP 导出。POST /api/v2/exports/preview 接受 `{receipt_ids:[ID]}`，返回 receipt_ids、missing（逐文件缺失）、count。0.4.16保留显式空数组及非法值，返回400并提示重新选择。省略receipt_ids或传null沿用全部未回收回执语义，原生窗口总是传入本次选定的ID。POST /api/v2/exports 使用相同参数及 allow_missing 布尔值，直接返回 ZIP，缺文件且未明确接受时409。正文链接需HTTPS，历史来源保持manual。

回执的work_id自0.4.16独立持久保存。删除已结束计划后，回执继续使用仍存在作品的当前分类，原投稿快照继续保留。旧库仅经现存计划回填关系，计划已删除且原关联缺失的旧回执保持历史分类。客户端编辑回执不能改变该作品关联。

## 0.2.0 执行与联动

- `GET /api/health` 返回 `{service:"XuzuoStudio",version}`，不含业务数据或访问令牌。
- `POST /api/v2/executor` 接受 `enabled:false` 暂停接领。原生服务对 `enabled:true` 返回 `409 queue_selection_required`，恢复时在队列明确选择任务。旧桌面入口仍兼容全局开关。响应的 `channel` 固定为 `chrome`，兼容旧请求中的 `msedge` 或 `chrome` 值。
- `POST /api/v2/publication-batches`：`{items:[{id,expected_revision}],idempotency_key}`，整批最多500条，逐条校验、锁定确认版本，返回 `{batch_id,items,succeeded,failed}`。成功只表示入队，不表示投稿成功。相同键与参数返回原批次。
- `POST /api/v2/publication-plans/{id}/start` 使用 `expected_revision:control_revision`，授权目标任务并启用接领。待开始和提交前暂停的任务都可开始，账号身份和预约窗口通过核对后才领取。已有提交记录的任务先进入核对流程。`save-and-queue` 显式传 `start:true` 获得同样授权，省略时保存待开始任务。
- `POST /api/v2/accounts/{id}/identity`：`{expected_revision,handle,sec_uid?}`。handle为公开抖音号；sec_uid只能选择从采集服务读取的已授权账号。存在未完成计划时禁止修改。冻结的身份进入计划快照，执行器以公开页面身份校验，不能用昵称或本机名称替代。
- `POST /api/v2/integration/config`：`{endpoint,device_id,enabled,token?}`。HTTPS必需，仅loopback fixture允许HTTP。非空token写入Windows凭据管理器；留空保持原值。未保存凭据时，目标地址会在首次连接时自动登记本机并领取设备凭据（`POST /v1/enrollments`），同时固定服务端证书SHA-256指纹（`tls_pin`）；证书变化会被拒绝并在错误码中返回 `bridge_certificate_mismatch`。更换地址或设备会清除缓存授权范围并要求配置对应凭据，未发送/已接受的历史事件不能静默转投另一目的地。
- `POST /api/v2/integration/accounts` 读取本设备获授权账号；尚未保存凭据时先自动登记本机再读取。配置版本变化时拒绝旧请求返回的授权范围。
- `POST /api/v2/integration/events/{id}/retry` 显式重试通知或查询。事件ID、批次和首次发送的内容保持固定。回执首次补全作品链接或保存同一主体的合法修改后，客户端按回执修订向原事件发送独立补证，再查询核对结果。已知主体的替换或清空在回执写入时返回 `409 receipt_target_readonly`。

tasks 另含 `batch_id`、`execution_authorized`、`phase`、`last_error`。执行前事务领取，写入 `execution_attempts`，调用浏览器提交前先事务保存意图，断连后进入 unknown/reconciling。已错过抖音预约窗口的计划转为 expired。平台明确成功提示在同一事务创建 platform 来源回执及采集待发送记录，截图与通知独立补齐。

0.4.17按next_attempt_at、created_at、id依次领取已到期通知。预约等待的旧轮询完成后重新排入各自的下次时间，新通知及到期重试共享这一顺序，事件标识、负载及终态规则保持原合同。

0.4.26 的工作区状态在每份回执上返回 `collection`，按回执 ID 关联对应通知。该字段包含通知状态和最近说明，缺少通知记录时为 `null`。账号的 `collection_binding` 描述已保存的对应关系、通知开关和最近读取的设备授权名单。更换设备、地址或访问凭据后，重新读取名单才会得到新的核对时间。

回执另保存 `submission_evidence`、`actual_music` 和可选 `platform_post_id`。提交和观察时间沿用适配器实际记录，跨午夜落库不改变投稿日期。导出CSV和HTML保留实际音乐，不能把指定曲目意图当作已经应用的曲目。

`integration.events` 的状态和协议详见 publish_bridge/README.md。采集结果没有完整投稿ID时只可返回checked，不能伪称逐条匹配成功；指定日期作品在实际预约时间之后才入队采集。

## 0.4.15 上传断点

断点属于内部执行记录，按作品与账号关联，使用原Chrome/CDP环境。上传文件前先持久登记编辑页归属和上传进行中状态，确认完成后保存有序媒体标识。取消或提交前失败时保留已确认完成的上传页并释放租约。未完成上传须先确认原页面终止，后续稿件才可接领。

取消后修改文案或音乐并新建计划时，只有原标签页、当前文档归属标记、账号身份、素材及顺序、页面媒体标识均一致才复用。新计划重新填写文案、音乐和公开时间，随机选曲会清除可识别搜索框中的旧曲名。原文档已结束，或可读页面的媒体标识不匹配、无法确认时，确认原上传结束后重新上传。页面暂不可读时暂停等待核对，当前视频重试仍采用重新上传。

提交意图与断点的 `fenced` 状态同事务保存。unknown或reconciling保留待核对状态，同一作品与账号组合须先明确处理原提交结果。全局执行位置释放后，其他稿件仍可继续。平台已确认成功的同一执行尝试重复写回时返回原回执，采集通知和下一条接领时间保持原值。

## 0.2.0 独立截图

0.4.16在截图反馈写库失败时保留原租约、图片及观察时间，并重试原反馈。成功反馈按同一租约与素材ID幂等返回，附件及修订号只增加一次。截图操作占用尚未结算时继续保留全局执行约束，活进程占用保护保持。原生工作台显示截图结果保存等待，恢复后清除该组件提示。

`POST /api/v2/receipts/{id}/capture` 输入 `{}`，安排或重试作品页截图。platform 来源的视频回执自动建立截图任务；人工登记和图文只在用户主动安排时建立。已有运行中任务保留当前租约。`GET /api/state` 的captures数组包含receipt_id、state、attempts、error、next_attempt_at。

状态为queued、running、retry、waiting_link、needs_attention、done。缺完整作品链接及投稿ID时waiting_link，不打开浏览器或忙轮询；保存对应回执链接会唤醒已有任务。截图只允许HTTPS抖音主站video/note及18至20位ID，校验导航后ID、作者公开标识和可见媒体，不能取管理页第一条、昵称或查看者头像作为证据。

截图和投稿在同一业务空间内共同互斥，跨账号仍逐个执行。截图尝试使用独立租约和心跳，普通失败最多4次，间隔30秒、120秒和600秒。作品身份错误要求处理，旧租约、错误作品ID或截图期间改过链接的结果会被拒绝。完成只增加附件修订，保留当前文字和其它已保存附件。失败或进程中断后，投稿回执和采集通知继续保留。应用退出后，在当前页面操作的超时或取消边界停止只读截图，未完成任务在下次启动恢复。活进程持有的执行位置持续保留，旧心跳本身不足以证明平台操作已经结束。

0.4.17在Chrome各启动入口启用CDPScreenshotNewSurface，使原容器截图可在后台最小化窗口完成，原截图核对及30秒时限继续使用。已经打开的Chrome复用原进程，正常退出并沿原账号入口重开后加载新特性。

预约作品的截图按回执实际 platform_publish_at 等到公开时刻，公开前保持待执行且不消耗尝试次数，平台提交成功仍立即完成回执。首次安排、补链接、人工重试及领取旧队列均采用同一规则。旧retry有早于公开时刻的有效started_at时，归还提前消耗的预算。旧needs_attention不自动唤醒，需明确重试。实际时间缺失时沿用即时行为，格式无效时提示核对。

## 0.4.5 目录、目标映射与执行预览

0.4.18按用户确认调整原生批量名称模板，`{文件夹}`使用作品在序作当前category_path的最末级，最外层使用界面名称“未分类”。每次新预览读取当前目录，已确认预览的应用及结果不明后的重试继续使用同一服务端preview_id与请求键。随机候选保留原分配。CSV与XLSX的素材路径映射继续使用原始来源信息。

`GET /api/state` 的 `library.folders` 为作品库、发布计划和发布记录共同使用的目录实体。作品、计划与回执均提供 `folder_id`、`category_path` 和顺序字段。计划快照中的 `library_origin` 保存创建时位置，现存作品位置优先，源作品已删除时按有效目录ID解析当前路径，目录失效时使用历史路径。作品另提供 `lock_task_ids` 和 `active_plan_count`。

原生目录树保持完整路径。目录复选框和“勾选当前目录内容”新增或取消的成员均受当前搜索、类型、账号、状态和日期筛选约束。此前显式勾选的筛选外条目继续保留，界面计数提示其数量。

`POST /api/v2/library/organize` 使用 `expected_revision` 和 `idempotency_key`。`move_works` 接受 `ids`、`parent_id` 和可选 `before_id`，整体校验并移动作品。`move_folders` 接受相同定位字段，先折叠已选祖先覆盖的子目录，再整体校验循环、锁定和同名冲突。请求成功只提升一次目录修订，原请求重试返回原结果。

`POST /api/v2/publication-batches` 和原生 `POST /api/v3/publication-batches` 的 `targets` 每项含 `work_id`、`expected_revision`、`account_id`。先在作品库保存标题、文案、话题、音乐和公开日期。传入稿件修改会返回 `work_content_readonly`。`targets` 省略 `start` 或传 `start:false` 时保存待开始计划，显式 `start:true` 才能授权。旧 `items` 合同继续沿用原来的默认值。每个目标独立返回结果及 `task_id`。同一作品与账号组合在本批和活动任务中均核对重复，其他作品或账号仍可安排。已完成的作品可以再次发布。

原生安排窗口通过 `GET /api/v4/native-arrangements/restrictions` 查已选作品。每次可传 1 至 500 个不同的 `work_id`。结果的 `items` 仅包含受限组合的 `work_id`、`account_id`、`task_id`、`status` 和 `can_view_queue`。状态 `active` 表示原计划仍有效，`verification` 表示提交结果待核对，`finishing` 表示原计划正在收尾。列全选会跳过这些组合，确认时服务仍重新核对最新状态。

`POST /api/v2/executor` 增加 `preview_enabled`、`action_delay_min_ms`、`action_delay_max_ms`、`post_delay_min_seconds` 和 `post_delay_max_seconds`。步骤范围为0至10000毫秒，条目范围为0至3600秒，最短值不得大于最长值。默认分别为300至1000毫秒和30至90秒。`executor.next_start_at` 保存下一条最早接领时间，重启保留等待截止。

`execution_monitor` 返回当前执行的任务、账号、阶段、进度、至多40项阶段事件和画面修订。`GET /api/v2/execution/preview?attempt_id=...&revision=...` 需要有效的 `X-Workspace-Token`，仅返回当前运行尝试的JPEG，响应带 `Cache-Control: no-store, private`。错误执行标识、旧修订或已结束画面会被拒绝。端点只读取内存帧，截图由发布线程按最多每秒一帧采集，任务结束或全局预览设置关闭时清帧。

## 0.3.2 账号唯一性

`POST /api/v2/accounts` 可带 `handle` 或 `sec_uid`，与账号创建原子提交。身份非空时使用与 `/identity` 相同的授权和去重规则。未提供身份的创建调用可后续绑定身份。

抖音号去除外侧空白后用casefold匹配，非空sec_uid精确匹配。新增和绑定检查所有账号，包括停用与回收账号。恢复和disabled转active时检查未回收账号，旧数据中两条都已回收的重复记录可明确恢复其中一条。

冲突返回409，code为 `duplicate_account`，field为 `handle` 或 `sec_uid`。可选嵌套details包含 `existing_account_id`、`existing_account_name`、`existing_account_trashed`，供原生界面定位已有账号或回收站。相同幂等键重放已完成请求时返回原结果。

## 0.4.0 登录后添加账号

原生添加入口调用 `POST /api/v2/account-logins`，携带 `idempotency_key`。服务分配独立登录环境并打开创作者中心，等待阶段仅建立登录会话。检测到连续两次一致的公开身份后，原子保存账号和身份关系。

`GET /api/v2/account-logins/{id}` 读取当前状态，`POST /retry` 重开该会话的浏览器，`POST /cancel` 取消添加并清理未保存的登录环境。重启中断可重试，旧代次的检测结果无法保存到重开的会话。取消与保存竞争时以实际保存结果为准。`GET /api/state` 的 `account_logins` 提供待处理会话。

已登录身份的抖音号在界面中只读。采集绑定使用 `/identity` 的 `collection_sec_uid`，只能选择本设备已获授权且与登录身份相符的账号。空值解除采集连接，保留登录识别的公开身份。旧 `sec_uid` 调用继续兼容。通知采集需要明确的采集授权关系，并核对投稿快照中的身份。

## 0.4.0 彻底删除与文件清理

五类回收对象均提供 `POST /api/v2/{accounts|works|publication-plans|receipts|library-folders}/{id}/purge-preview`。预览返回 `can_delete`、阻碍事项、删除影响、保留内容、`expected_revision` 和 `preview_token`。发布或截图仍在进行时，返回可定位的处理事项。

确认调用同一路径的 `/purge`，携带 `confirmed:true`、预览中的版本与令牌、`idempotency_key`。预览有效期为10分钟，记录、素材引用或关联任务改变后要求重新预览确认。响应不明确时沿用相同内容与幂等键读取原结果。

删除账号清除账号及本机登录环境，保留发布历史、回执和历史公开身份，作品解除账号关联。关闭仍打开的对应浏览器使用 `POST /api/v2/accounts/{id}/close-browser`。共享素材继续保留，文件清理失败持久化到 `GET /api/state` 的 `deletions`。`POST /api/v2/purge-cleanup/retry` 可携带 `deletion_id` 重试单项，省略时处理所有待清理记录。

### 存储维护与历史记录修复

设置页的四项存储策略各有独立开关和天数。通过 `GET /api/v4/storage-retention` 读取当前设置，通过 `PATCH` 向同一地址仅提交修改过的字段，响应返回全部字段。开关接受布尔值，天数接受 1 至 3650 的整数。文件清理服务在启动时和之后每小时检查已启用的策略。

| 对象 | 开关及默认值 | 天数字段及默认值 | 到期处理 |
| --- | --- | --- | --- |
| 从未挂接的上传 | `orphan_uploads_enabled`，开 | `orphan_uploads_days`，30 | 按上传登记时间判断。删除前再次检查当前开关、天数和引用。 |
| 列表中的已完成发布历史 | `completed_history_enabled`，关 | `completed_history_days`，180 | 按公开、受理、创建及后续业务更新中的最近时间判断，将已确认完成的计划和回执移入回收站。 |
| 回收站中的发布历史 | `recycled_history_enabled`，关 | `recycled_history_days`，180 | 从实际进入回收站的时刻重新计时。仍成对存在的终态计划与回执，须两者均已回收且都已满保留期，才可彻底删除。 |
| 已完成的文件清理日志 | `cleanup_history_enabled`，关 | `cleanup_history_days`，365 | 按清理完成时间移除日志及其压缩归档。待重试的记录继续留在工作队列。 |

上传登记适用于新版 `POST /api/v2/media`。首次挂接后，作品、计划快照、回执或批量预览接管素材的保留期，回收站中的记录也持有引用。缺少登记的旧文件继续保留。用户恢复过的计划或回执会阻止同一对发布记录再次自动移入回收站。未结束的发布、待核对的提交、未完成的截图、采集通知和编辑器清理都阻止历史自动回收。作品、账号、幂等结果和提交核对所需证据继续保留。

删除预览有效期为 10 分钟。清理日志满 30 天后可无损压缩归档至 `deletion_history`，关闭日志淘汰时仍保留原记录的全部字段。日志独立于操作结果缓存，清理日志到期后仍可按原幂等键重放结果。

升级时，旧作品、计划及回执的素材和分类只回填一次。遇到无法读取的 JSON 或损坏的素材条目时，记录列表显示“历史记录待修复”，状态中带 `recovery_required: true`。工作区在 `catalog_recovery` 保存原表名、记录 ID、原始内容和原因；其它记录可继续使用。待修复期间暂缓可能涉及未知引用的素材删除。

维护人员可先在工作区副本中按记录 ID 核对 `catalog_recovery.original` 和已知完整的原始资料。确认修正内容后，在停用服务的工作区调用 `workbench.catalog_migration.repair_record(store, table, record_id, corrected)`，其中 `corrected` 为核对后的完整对象，`table` 为 `drafts`、`tasks` 或 `receipts`。修复事务同时校验素材、更新修订号，并将修复前原文留存在 `catalog_repairs`。隔离过的计划继续保留其原有提交状态，须经正常排队流程重新授权。
