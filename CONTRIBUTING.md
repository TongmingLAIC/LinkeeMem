# Contributing / 贡献指南

Read [AGENTS.md](AGENTS.md) before changing architecture or product behaviour. Use Python 3.11+ and uv with the committed `uv.lock`. Keep changes focused, preserve unrelated working-tree edits, and explain the user-visible result and the verification in the pull request.

## Recognizing contributions

LinkeeMem follows the [All Contributors specification](https://allcontributors.org/en/project/specification/requirements/). Code, non-code and one-time contributions all count; there is no minimum commit count. The same contributor table appears in [README.md](README.md) and [README.zh-CN.md](README.zh-CN.md), generated from [.all-contributorsrc](.all-contributorsrc).

| Contribution / 贡献                    | Examples / 示例                                                                         | All Contributors types                          |
| -------------------------------------- | --------------------------------------------------------------------------------------- | ----------------------------------------------- |
| Implementation / 开发                  | Tools, storage, retrieval, experience settling / 工具、存储、检索、经验沉淀             | `code`, `tool`                                 |
| Documentation / 文档                   | Guides, README translations, examples / 指南、README 翻译、示例                         | `doc`, `translation`, `example`                |
| Testing / 测试                         | Unit tests, recall regression cases, bug reports with reproductions / 测试与可复现的报告 | `test`, `bug`                                  |
| Deployment and tooling / 部署与工具    | Start scripts, packaging, dependency upgrades / 启动脚本、打包、依赖升级                 | `infra`, `tool`, `build`                       |
| Feedback / 反馈                        | Ideas, user testing / 想法、使用体验                                                     | `ideas`, `userTesting`                         |
| Community and maintenance / 社区与维护 | Reviews, answering questions, maintenance / 评审、答疑、维护                            | `review`, `question`, `maintenance`            |

Use the [full contribution key](https://allcontributors.org/en/project/specification/emoji-key/) when another category fits better. All Contributors records attribution; it does not replace [LinkeeMem's license](LICENSING.md) or transfer copyright.

### Add or correct a credit

Open an [issue](https://github.com/TongmingLAIC/LinkeeMem/issues) titled "Contributor request", or include the credit in a pull request. You can nominate yourself or someone else. Include the preferred public name and profile, the contribution types and a link or short description of the work. A code commit is not required. Avoid private information, and agree on public credit for security work through [SECURITY.md](SECURITY.md) first.

添加或更正署名时，可以[提交 Issue](https://github.com/TongmingLAIC/LinkeeMem/issues)（标题写明“贡献者登记”），也可以随 Pull Request 一起提交。请提供公开署名与主页、贡献类型，以及相关链接或说明；可以登记自己或推荐他人，不要求有代码提交。请勿填写私密信息；安全相关的贡献先按 [SECURITY.md](SECURITY.md) 私下沟通，再确认公开署名。

Maintainers verify the contribution and update [.all-contributorsrc](.all-contributorsrc), which produces the contributor table in both README languages. Entries are ordered by number of commits, descending, with ties ordered by account name in a case-insensitive way; contributors without commits stay after them, also by account name. This is a display rule, not a minimum contribution threshold or a measure of non-code work. Do not merge two accounts without the contributor's confirmation, and respect requests to correct or remove a public credit.

维护者核对贡献后更新 [.all-contributorsrc](.all-contributorsrc)，并重新生成两份 README 里的贡献者表格。条目按提交数降序排列，同数按账号名排序；没有提交计数的贡献者排在后面。这只是展示规则，不是贡献门槛，也不衡量非代码工作。未经本人确认不合并不同账号；署名更正或移除的请求应予尊重。

After editing the configuration, regenerate both tables with:

```sh
npx --yes all-contributors-cli@7.0.3 generate
```

`all-contributors-cli` reads `.all-contributorsrc` and rewrites only the sections between the `ALL-CONTRIBUTORS` markers of each file listed there; it does not query GitHub, so the ordering above is the order of the configuration file. For someone without a GitHub account, add their name, contribution types and `avatar_url` by hand; `docs/assets/contributors/avatar.svg` is the neutral avatar to use when no picture is available. Check both README tables and submit the configuration and the generated changes together through a pull request.

### AI-assisted contributions

AI-assisted work is welcome. The READMEs acknowledge Cursor and ZCode as development collaboration tools, separately from contributor account counts. Submitters remain responsible for understanding the proposed change, verifying its behaviour and checking the rights to contributed material. Describe relevant tool assistance and the verification in the pull request when it helps reviewers assess the work; maintainers review and accept the resulting contribution.

欢迎使用 AI 协助开发、测试与文档工作。Cursor 和 ZCode 作为开发协作工具单独致谢，不计入贡献者账号。提交者仍负责理解改动、验证行为与确认材料权利，并在有助于评审时说明工具参与的情况和验证方式。

## Branches and pull requests

`master` is the integration branch. Submit changes through a pull request against it. Name the source branch `<type>/<short-description>` with lowercase letters, digits and hyphens.

| Change                                     | Prefix      | Example                              |
| ------------------------------------------ | ----------- | ------------------------------------ |
| New feature or enhancement                 | `feature/`  | `feature/event-memory`               |
| Bug fix, including urgent production fixes | `fix/`      | `fix/mcp-session-resume`             |
| Documentation only                         | `docs/`     | `docs/readme-contributors`           |
| Refactoring without a behaviour change    | `refactor/` | `refactor/recall-fusion`            |
| Tests only                                | `test/`     | `test/hybrid-recall-paraphrases`     |
| Tooling, dependencies or maintenance      | `chore/`    | `chore/upgrade-mcp-sdk`              |

Create the source branch from the latest `master` and push it to your fork if you have read-only access upstream. Do not rewrite or force-push shared branches.

`master` 是集成分支，修改通过 Pull Request 提交。分支名写成 `<类型>/<简短描述>`，只用小写字母、数字和连字符。从最新的 `master` 拉出分支；对上游只有只读权限时推到自己的 fork。不要改写或强推共享分支。

## Repository mirrors

GitHub is the project's platform for contributions and review. [Gitee](https://gitee.com/tlaic/LinkeeMem) provides a mirror that maintainers refresh from GitHub; it may lag behind. Open pull requests and issues on GitHub.

GitHub 是项目的贡献与评审平台。[Gitee](https://gitee.com/tlaic/LinkeeMem) 是由维护者从 GitHub 刷新的镜像，可能滞后。Pull Request 和 Issue 请在 GitHub 上提交。

## Reporting and review

Open an issue with the version or commit, platform, steps, expected result and actual result. Send suspected vulnerabilities through [SECURITY.md](SECURITY.md). For a pull request, identify the affected component and link the issue when one exists. The maintainers triage incoming changes and request a reviewer for the affected area; there is currently no guaranteed review turnaround.

提交 Issue 时写明版本或提交、平台、复现步骤、预期结果和实际结果。疑似漏洞请按 [SECURITY.md](SECURITY.md) 私下报告。Pull Request 里注明涉及的组件，有关联的 Issue 一并附上。维护者会分拣收到的改动并请相应方向的评审人；目前不承诺评审时限。

## Checks

```sh
uv sync --locked
uv pip check
uv run --locked python -m unittest discover -s tests -v
```

The suite uses local fake model and embedding services and does not call a real model; it must not depend on a developer's `.env`. `tests/test_recall_regression.py` is a fixed set of Chinese recall cases, and a change that makes it fail changes what users see. Run the files one at a time when you need to isolate a failure. After changing dependencies, update `uv.lock` and confirm with `uv lock --check`. There is no mandatory formatter or linter; follow the style of the surrounding code. When behaviour changes, update both README languages and the documents under `docs/`.

这套测试使用本地的假模型服务和假向量服务，不访问真实模型，也不应依赖开发者本机的 `.env`。`tests/test_recall_regression.py` 是固定的中文召回用例，它失败说明用户看到的结果变了。需要定位问题时可以按文件逐个运行。改动依赖后更新 `uv.lock`，并用 `uv lock --check` 确认。项目没有强制的格式化或静态检查工具，请沿用周围代码的写法。行为有变化时，同步更新两份 README 和 `docs/` 下的文档。

## Change boundaries

- Preserve ids, ownership, permissions and persisted history. Applied database migrations are immutable; add forward migrations with an upgrade path for existing stores.
- Keep tool calls safe to run concurrently: no process-wide locks held while waiting on a model, no module-level mutable state shared between calls.
- Keep parameters lenient: a count or switch that is out of range or of the wrong type is corrected and reported in the result, not rejected.
- Include a regression test for a behavioural bug. Check call sites, exports and tests when removing a retired implementation.
- Keep actual environment settings, credentials, internal deployment notes and personal data outside version control. Public documentation may contain generic instructions and sanitised templates.
- Follow [SECURITY.md](SECURITY.md) for vulnerabilities. Do not post secrets or private data in issues or pull requests.
- When adding code from another project, keep its copyright, LICENSE and NOTICE files, and record it in the root [NOTICE](NOTICE).

## License of contributions

LinkeeMem's original code is licensed under `Apache-2.0`. Contributors retain their copyright, and contributions to LinkeeMem's code are submitted under `Apache-2.0`; changes to separately licensed components preserve their applicable terms. Only submit work you have the right to contribute. See [LICENSE](LICENSE) and the [licensing guide](LICENSING.md).
