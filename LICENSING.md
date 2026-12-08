# LinkeeMem licensing / 开源协议与商业授权

[English](#english) · [简体中文](#中文说明)

## English

### Open-source license

Except where a file or component specifies its own license, original code in LinkeeMem is licensed under the **Apache License, Version 2.0** (`Apache-2.0`). The full, unmodified license is in [LICENSE](LICENSE). This guide is explanatory and adds no terms or restrictions.

The license permits commercial and non-commercial use, modification and redistribution, including derivative works distributed under other terms or in closed-source form. It also includes a patent license from each contributor covering their contributions. A company, revenue or a closed-source product built on LinkeeMem does not by itself require a separate commercial agreement.

| Use                                                                         | License conditions                                                                                                                                                                                      |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Run an unmodified copy                                                      | Nothing is distributed, so no notice condition applies.                                                                                                                                                 |
| Redistribute source or binaries, with or without changes                    | Give recipients a copy of the license, keep copyright, trademark and attribution notices, mark modified files as changed, and include the NOTICE file when the work includes one (section 4).          |
| Distribute a derivative under another license or in closed-source form      | Permitted. The conditions above still apply to the LinkeeMem code and its notices.                                                                                                                   |
| Use the project's names, such as LinkeeMem or 灵玑, to promote a product    | Not granted by the license (section 6); ask the maintainers.                                                                                                                                            |

The software is provided "AS IS", without warranty or liability terms beyond those in the license (sections 7 and 8).

### Third-party components

| Scope                                                                                          | Applicable terms                                                                                                                                   |
| ---------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| Storage engine in `src/linkeemem/engine/`, derived from DataMind 2.1.0                          | Apache-2.0; see [NOTICE](NOTICE) and the [engine license](src/linkeemem/engine/LICENSE).                                                             |
| Event memory derived from OS-Memory, on the experimental branch `feature/event-memory`           | Apache-2.0; its license and notice files ship with that branch.                                                                                     |
| The experience component in `src/linkeemem/evolution/`, contributed directly by ZTE             | Included in this project and covered by its license.                                                                                                |
| Dependencies installed with the project                                                        | Their own licenses.                                                                                                                                 |

Keep the existing copyright, LICENSE and NOTICE files of everything you redistribute. These pointers are a guide, not a complete inventory of a distribution.

### Commercial licensing and other permissions

Commercial use, including closed-source distribution, needs no separate agreement. For permissions the license does not grant, such as using the project's names in a product, write to **lierlu@tlaic.ac.cn** with a short, non-confidential description. Any additional permission requires a separate written agreement with the rights holders; an email exchange, the README or this guide does not by itself grant it.

### Contributions and existing rights

Contributors retain their copyright. Contributions to LinkeeMem's code are submitted under `Apache-2.0`; changes to separately licensed components preserve their applicable terms. Submit only work you have the right to contribute, and keep the licence and notice files of third-party code. See [CONTRIBUTING.md](CONTRIBUTING.md).

### Authoritative references

- [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)
- [Apache licensing FAQ](https://www.apache.org/foundation/license-faq.html)
- The checked-in [LICENSE](LICENSE) is the unmodified text published at <https://www.apache.org/licenses/LICENSE-2.0.txt>.

## 中文说明

### 开源许可

除文件或组件另有声明外，LinkeeMem 的原创代码采用 **Apache License 2.0**（SPDX 标识 `Apache-2.0`）。完整、未改写的协议见 [LICENSE](LICENSE)。本指南只作解释，不增加条款或限制。

协议允许商业和非商业使用、修改和再分发，包括以其他条款或闭源形式分发衍生作品，并包含每位贡献者对其贡献授予的专利许可。不会仅因为使用者是企业、获得收入或基于 LinkeeMem 做闭源产品，就要求另签商业授权。

| 使用方式                                   | 协议要求                                                                                                                                   |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| 运行未修改版本                             | 没有分发行为，不涉及声明条件。                                                                                                             |
| 分发源码或二进制程序，不论是否修改         | 向接收者提供协议副本，保留版权、商标和归属声明，标明改动过的文件，作品带有 NOTICE 文件时一并附上（第 4 条）。                                |
| 以其他协议或闭源形式分发衍生作品           | 允许。上述条件对 LinkeeMem 的代码及其声明仍然适用。                                                                                        |
| 使用项目名称（如 LinkeeMem、灵玑）宣传产品 | 协议不授予此项权利（第 6 条），请联系维护者。                                                                                              |

软件按“原样”提供，除协议第 7、8 条外不附带其他保证或责任条款。

### 第三方组件

| 范围                                                         | 适用许可                                                                       |
| ------------------------------------------------------------ | ------------------------------------------------------------------------------ |
| `src/linkeemem/engine/` 下来自 DataMind 2.1.0 的存储引擎       | Apache-2.0；见 [NOTICE](NOTICE) 和[引擎许可证](src/linkeemem/engine/LICENSE)。 |
| 实验分支 `feature/event-memory` 上来自 OS-Memory 的事件记忆    | Apache-2.0；许可证和声明文件随该分支提供。                                    |
| 中兴直接贡献的 `src/linkeemem/evolution/` 经验部分              | 属于本项目，按本项目许可提供。                                                 |
| 随项目安装的依赖                                             | 各自的许可证。                                                                 |

再分发时请保留各部分已有的版权声明、LICENSE 和 NOTICE 文件。这里只是指引，不是分发内容的完整清单。

### 商业授权与其他许可

商业使用（包括闭源分发）无需另行签约。协议未授予的权利，例如在产品中使用项目名称，请致函 **lierlu@tlaic.ac.cn**，用不涉密的简短说明。任何额外许可都须与权利人另行签署书面协议；邮件交流、README 或本指南本身不构成授权。

### 贡献和既有权利

贡献者保留著作权。对 LinkeeMem 代码的贡献按 `Apache-2.0` 提交；对单独许可组件的修改保留其适用条款。请只提交自己有权贡献的作品，并保留第三方代码的许可证和声明文件。详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

### 权威资料

- [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)
- [Apache 许可常见问题](https://www.apache.org/foundation/license-faq.html)
- 仓库中的 [LICENSE](LICENSE) 是 <https://www.apache.org/licenses/LICENSE-2.0.txt> 发布的未改写文本。
