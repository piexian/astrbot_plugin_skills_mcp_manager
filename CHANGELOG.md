# 更新日志
<!-- 更新日志只记录插件用户最终可见的功能变化和插件运行行为变化；仓库整理、开发工具、测试、文档与 CI 等内部改动不记录，未发布版本的中间开发过程和阶段性修复不单独记录，按最终交付的插件用户可见行为归纳。 -->

## [0.3.0] - 2026-12-6

### Changed
- 插件的最低运行要求提高到 AstrBot 4.30.3 和 Python 3.12。
- Skill 和 MCP 列表仍对所有人开放，其余 AI 管理工具要求本次调用具备管理员权限。
- Skill 和 MCP 交互只接受发起人在原会话的回复。无法识别发起人或发起消息没有管理员权限时不开始交互，回复没有管理员权限时取消操作。
- `/mcp add` 和 `/mcp update` 的连接进度和结果随发起命令返回，更新提示不展示原配置。
- 新增 MCP 服务器会检查重名和工具命名空间冲突。更新时保留其他服务器的改动；如果目标已变化，要求重新提交。启停或保存失败时分别报告配置和连接状态。
- MCP 查询分开显示配置开关与运行状态，仅配置 URL 时传输方式标为 `auto`。工具名称区分服务器原名和宿主注册的模型工具名；公开列表不含配置，管理员查看的 URL、参数、请求头、环境变量和凭据值均已隐藏。
- AI 安装和 ZIP 更新按当前会话的运行时取文件：`sandbox` 只从该沙盒下载，`local` 和 `none` 只接受已有宿主 ZIP 的绝对路径。
- `/skill install` 和 `/skill update` 保留平台附件原件，确认后的结果随原命令返回。安装、更新或删除成功后，插件等待 AstrBot 尝试同步到活动沙盒。
- Skill 清单分别展示同名来源。管理命令和 AI 工具接受清单中的资源键或唯一名称；同名时列出可选键，不自动选择。

## [0.2.6] - 2026-10-17

### Added
- `/skill ls` 与 `list_skills` 分级展示全局 Skills、插件级 Skills（随插件提供、全局可用、只读）和当前会话工作区 Skills（仅当前会话生效、不可全局加载），并标注所属插件、预置/只读状态与同名覆盖关系。
- 新增工作区专属 Skill 保护：全局启用、禁用、删除、更新及安装上传在操作前检查同名工作区 Skill，命中即返回 `readonly_skill` 及原因。
- 插件内置与沙盒预置 Skill 视为只读，更新和删除被拒时说明所属插件。
- `/skill files` 与 `/skill read` 支持当前会话工作区 Skill；`local` 运行时优先工作区，其余运行时优先全局与插件。
- 补充插件级/工作区 Skill 分离展示、只读保护与目录越界拒绝的集成测试。

### Changed
- 服务层日志统一改用 `astrbot.api.logger`。
- 待投递扫描报告改为通过请求的 `extra_user_content_parts` 注入临时片段，不再改写 `request.prompt`。
- `list_skills` 结果新增 `global_skills`、`plugin_skills`、`workspace_skills`、`runtime` 与 `workspace_note` 分组字段，`skills` 仍为全量列表。
- AI 工具描述与 README 明确作用域：启用、禁用与删除仅作用于全局 Skill。
- `list_skills` 按方法签名决定是否传入 `runtime`，兼容不支持该参数的 AstrBot 版本。

### Fixed
- 工作区根解析统一经数据库查询并设 3 秒超时，失败回退默认工作区，避免列表与作用域校验阻塞。
- 测试加载改用隔离的临时 `ASTRBOT_ROOT`，不再依赖真实 AstrBot 环境。

### Security
- 插件 Skill 目录解析限定在 `plugins_root` 或内置插件目录内，工作区 Skill 目录须位于工作区 `skills` 下且含 `SKILL.md`，符号链接越界即拒绝。
- 只读与权限错误单独捕获，返回明确的只读或受保护说明，不再回落到通用失败提示。

## [0.2.5] - 2026-10-17

### Added
- Skill 安装和更新后归一化文件权限：Linux 按父目录权限范围补足目录遍历与文件读取位，Windows 重置异常 NTFS ACL 后复核实际权限，归一化失败即回滚。
- 安装前增加已装 Skill 和插件的权限非阻断审查，报告以 `legacy_skill_permission_risk` 提示权限范围异常，以及切换普通用户启动后可能无法读取 Skill 的风险。
- 补充权限归一化、旧 Skill 审查、Windows SDDL 解析和 `0o000` 权限修复的单元测试。

### Changed
- 临时交换目录以 `0o755` 创建，避免 Windows Python 3.12.4+/3.13+ 上 `mkdtemp` 的 `0o700` 生成仅管理员的受保护 DACL 并阻断权限继承。
- 已装 Skill 权限仍异常时重新写入其文件，修复权限范围。
- 精简 README 使用说明，移除实现细节。

### Fixed
- 单文件更新在权限归一化失败时恢复原内容和权限；目录替换在归一化或切换失败时还原备份。
- Linux 归一化改为按需设置权限位，并通过无跟随句柄确认目标未发生并发变更。

### Security
- CI 工作流权限收窄为 `contents: read`，并固定 Ruff 版本。
- NTFS ACL 检查覆盖 DACL 继承标记、显式拒绝和仅管理员可访问等权限范围异常，SDDL 校验细化到十六进制掩码、符号权限和 IO 继承 ACE。

## [0.2.0] - 2026-09-08

### Added
- 命令与交互模式支持 GitHub、skills.sh、ClawHub、腾讯 SkillHub 和 SkillsMP 链接安装/更新，下载完整候选内容后继续扫描和确认。
- 新增可选 GitHub Token 和 SkillHub API Key，支持私有 GitHub 仓库读取与 API 限流额度提升。
- 新增日语界面翻译及审查回复语言配置，支持简体中文、English、日本語，确认词分别为 `确认`、`confirm`、`確認`，仅精确匹配。
- 可选配置 Skill 审查模型，命令指定后直接返回其文本报告，留空使用主模型；AI 工具仍返回报告及审阅意见。
- 本插件的 Skill 安装、ZIP 更新和单文件更新统一执行写入前离线静态扫描，返回风险项、完整性、规则版本和候选内容指纹。
- AI 工具新增 `skill_scan_mode`；命令先报告、后等待同用户精确回复所选语言的确认词，默认五分钟超时不安装。新增 `--force` 忽略内容分析，但仍须确认并通过包结构检查。
- 所有工具结果包含扫描报告；未指定审查模型的命令在主模型失败时保留报告，后续请求补投，不恢复已过期的安装授权。
- 添加扫描、安装回滚、模型回传和 AstrBot 入口集成测试。

### Changed
- 命令安装不再隐式覆盖同名 Skill；ZIP 更新统一保留原有启用状态。

## [0.1.10] - 2026-05-04

### Added
- 新增 `.astrbot-plugin/i18n/zh-CN.json` 和 `en-US.json`，支持插件名称、描述和配置文本的国际化展示。

## [0.1.9] - 2026-05-02

### Changed
- 移除 `list_skill_files`、`read_skill_file`、`update_skill_file` 三个 LLM Tool，Skill 文件读写统一委托给 AstrBot 内置文件工具。
- 内置 Skill 改为英文版，补充 Computer Use 未开启时的引导说明，修正 sandbox 模式下的文件路径描述。
- 插件配置说明限定为 MCP 配置 diff 编辑，最低 AstrBot 版本调整为 `>=4.23.6`。

## [0.1.8] - 2026-05-02

### Added
- 新增插件 Logo。

## [0.1.7] - 2026-03-31

### Security
- **管理员权限扩展**：`list_skill_files`、`read_skill_file` 和 `/skill files`、`/skill read` 新增管理员校验。
- **MCP 名称校验**：`/mcp config`、`/mcp update` 新增 `_MCP_NAME_RE` 名称白名单校验。
- **配置持久化校验**：`mcp_on`、`mcp_off`、`mcp_del` 检查 `save_mcp_config()` 返回值。
- **MCP 更新回滚**：启用失败时自动恢复旧配置并重新启用旧服务。
- **原子 ZIP 更新**：覆盖前备份现有文件，复制失败时自动回滚。
- **ZIP 名称预校验**：覆盖前验证 ZIP 内 Skill 名与目标一致。
- **脱敏增强**：`_mask_sensitive_config` / `_mask_sensitive` 递归处理嵌套列表。
- **错误信息脱敏**：异常消息改为通用描述，内部细节仅输出日志。
- **Diff 性能防护**：`target_content` 限制 50000 字符上限。

### Changed
- **纯文本状态标签**：移除所有 emoji，使用 `[成功]` `[失败]` `[警告]` `[运行中]` 等纯文本标签。
- **Diff 编辑提示**：工具描述中新增长度上限提示。
- **批量文件处理**：`/skill install` 和 `/skill update` 支持单消息包含多个 ZIP 文件。

### Fixed
- `/skill install`、`/skill update` 处理同一消息中的所有附件文件。

## [0.1.6] - 2026-03-26

### Added
- **沙盒环境适配**：`install_skill` 和 `update_skill_from_zip` 支持沙盒路径，通过 `ComputerBooter.download_file()` 下载到主机安装。
- **运行时感知**：`list_skills` 根据 `computer_use_runtime` 传入 `runtime` 参数。
- **安装后同步**：Skill 安装/更新后自动触发 `sync_skills_to_active_sandboxes()`。
- **`skill_name_hint` 参数**：`install_skill` 新增可选参数，允许指定安装后的 Skill 名称。
- **网络安装指南**：SKILL.md 新增 URL 安装流程章节。

### Changed
- `_SKILL_NAME_RE` 从 `^[A-Za-z0-9._-]+$` 更新为 `^[\w.-]+$`，支持中文 Skill 名称。
- `install_skill` 支持 ZIP 根目录直接包含 SKILL.md 的结构。

### Fixed
- `install_skill` 新增 `FileExistsError` 处理，重复安装时返回友好提示。

## [0.1.5] - 2026-03-14

### Added
- **编辑模式**：`update_skill_file` 和 `update_mcp_server` 支持 IDE 风格 diff 编辑。
- 新增 `_conf_schema.json` 插件配置（`diff_mode` / `diff_match_threshold`）。

### Fixed
- `mcp_on`：先连接后保存，避免连接失败时配置已被标记为启用。
- `mcp_off`：先断开后保存，避免断开失败时配置已被标记为禁用。
- `mcp_add`：启用失败时回滚已保存的配置。
- `UpdateMcpServerTool`：检查 `save_mcp_config` 返回值。

### Security
- 路径遍历修复：`skill_files`/`skill_read`/`skill_update` 添加 `_SKILL_NAME_RE` 名称校验。
- 路径边界加固：从 `str.startswith()` 改为 `relative_to()`，防止前缀混淆和跨 Skill 访问。
- Zip Slip 防护：解压前验证所有 ZIP 成员路径。
- ZIP 名称一致性：`UpdateSkillFromZipTool` 验证 ZIP 内 Skill 名与目标一致。
- 错误信息规范化：MCP 工具错误返回 `type(e).__name__: e` 格式。

### Changed
- 文件计数改为递归统计（`rglob`）。

<details>
<summary>历史版本</summary>

## [0.1.0] - 2026-03-12

### Added
- 9 个 Skills 管理 LLM Tool（列表、启用、禁用、删除、安装、文件操作、ZIP 更新）
- 7 个 MCP 服务器管理 LLM Tool（列表、配置查看、启用、禁用、添加、更新、移除）
- `/skill` 命令组和 `/mcp` 命令组
- 内置 Skill `skills-mcp-manager`：AI 指令手册
- 管理员权限校验、MCP 配置自动脱敏、连接测试和二次确认机制
- GitHub Issue 模板和 CI 工作流

</details>
