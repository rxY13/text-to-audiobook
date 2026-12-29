# 文本转有声书 · Text to Audiobook

[![GitHub Actions](https://github.com/rxY13/text-to-audiobook/actions/workflows/ci.yml/badge.svg?branch=fix%2Fgemini-audit-20261227&event=push)](https://github.com/rxY13/text-to-audiobook/actions/workflows/ci.yml?query=branch%3Afix%2Fgemini-audit-20261227)

长文本生成音频可能跨越多次连接和服务重启。网页和 Java 客户端用任务 ID 跟踪进度，恢复时复用已完成段落，最后按章导出 WAV 和原文。

**零模型体验**　在仓库根目录执行 `python app/server.py --open`。默认 `demo-tone` 生成短提示音，无需 GPU 或额外 Python 包。生成人声请看[模型接入](docs/providers.md)。

[测试](#测试) · [工程基准](docs/BENCHMARK.md) · [设计说明](docs/design.md)

## 从提交到归档

```mermaid
flowchart LR
    A[网页或 Java CLI] --> B[Python HTTP 服务]
    B --> C[去重并落盘]
    C --> D[单进程任务队列]
    D --> E[逐段生成 WAV]
    E --> F[按章合并与 ZIP 归档]
    E --> G[磁盘检查点]
    G -->|重启后暂停| H[用户确认继续]
    H --> D
```

- **并发提交。** [任务引擎](app/core.py)在进程内加锁，入队前持久化幂等键和请求摘要。同键同内容返回原任务，改动正文则拒绝。
- **崩溃恢复。** 分段文件先写临时文件再替换。重启后校验已有进度，用户继续时复用有效段落。合并完成后才提供最终归档。
- **统一音频格式。** [音频适配器](app/adapters.py)以 Float32 解码，拒绝空数据和非有限值，混合为单声道，必要时重采样并限幅，最终写出 24 kHz PCM16 WAV。

## 本机实测

Windows 11 · i7-12650H · Python 3.13.5 · 单进程与本地文件存储，无外部数据库

| 场景 | 样本 | 观测结果 |
|---|---|---|
| 中英分章断句 | 每本 234,892 字符，重复 10 次 | 约 399 万字符/秒，每本 100 章、1,500 段 |
| 同键提交 | 16 线程 | 16 次响应指向同一个任务 |
| 进程异常退出 | 第 4 段中断 | 重启后 43.88 ms 识别 3/12 进度，继续后完成 12/12 |
| HTTP Range 读取 | 100 次串行请求，每次 4 KiB | P95 24.07 ms，全部返回 206 且字节一致 |

字符吞吐只计文本切分。恢复与下载使用提示音，无法推算人声合成速度。安装 NumPy 和 SoundFile 后执行 `python -X utf8 tests/benchmark.py`。[查看复现环境与计时边界](docs/BENCHMARK.md)。

仓库名为 `text-to-audiobook`。为兼容已有脚本，Java 包名、`SuisenClient`、`suisen.jar`、`SUISEN_*` 环境变量及会话 Cookie 沿用原标识，命令和 API 不变。

## 第一次运行 · Windows 浏览器演示

1. 准备 Python 3.12。将源码解压到新文件夹，进入能看到 `README.md`、`app` 和 `examples` 的那一层。在资源管理器地址栏输入 `powershell`，回车。
2. 逐行执行下方命令。如果系统找不到 `python`，安装 Python 3.12 后重新打开终端，或用已安装的 `py -3.12` 代替 `python`。

```powershell
python --version
python app/server.py --open
```

3. 保留终端窗口。浏览器没有打开时，访问[本机页面](http://127.0.0.1:8796/)，按提示输入终端显示的访问令牌。请勿分享令牌或带令牌的网址。
4. 在「有声书工坊」点「导入 TXT / MD」，选择 [examples/story.txt](examples/story.txt)。使用「离线演示 · 提示音（非人声）」，点「预览分段」，再点「加入生成队列」。
5. 完成后下载并解压 ZIP。应看到两份章节 WAV 和 `原文.txt`。听到提示音就符合预期。用完后回到启动窗口按 Ctrl+C 停止服务。

## 可选 · 用 Java 提交和导出

准备 JDK 17 和 Maven 3.9，首次构建需联网下载依赖。保持上面的服务运行，在同一目录再打开一个 PowerShell 窗口。先确认 `mvn -v` 显示 Java 17，再确认构建输出 `BUILD SUCCESS`。

```powershell
mvn -v
mvn -f java-client/pom.xml verify
```

逐行执行。第一行会等待输入，请只粘贴启动窗口中「访问令牌」后面的值。令牌会显示在本机屏幕上。提交成功后应看到一个 32 位任务 ID；若提交报错，先停止并检查令牌和服务地址。

```powershell
$env:SUISEN_TOKEN = Read-Host "Token"
$env:SUISEN_PROFILE = "demo-tone"
$env:SUISEN_URL = "http://127.0.0.1:8796"
$jobId = java -jar java-client/target/suisen.jar submit examples/story.txt zh book-demo-1
$jobId
java -jar java-client/target/suisen.jar status $jobId
java -jar java-client/target/suisen.jar export $jobId story.zip
Remove-Item Env:SUISEN_TOKEN
```

当前目录会出现 `story.zip`。已有同名文件时，请更换输出名，客户端不会覆盖文件。重做演示前需重新输入令牌。

如果 Windows 上 Java 把中文路径显示成问号，可以通过环境变量传入完整路径。在 PowerShell 中设置好令牌后，运行以下命令。

```powershell
$env:SUISEN_PATH = '中文 故事.txt'
$jobId = java -jar java-client/target/suisen.jar submit --env-path zh
$env:SUISEN_PATH = '导出 结果/story.zip'
java -jar java-client/target/suisen.jar export $jobId --env-path
Remove-Item Env:SUISEN_PATH, Env:SUISEN_TOKEN
```

`submit` 返回后无需保持终端连接。`export` 等到服务端完成归档，再流式下载。长任务也支持 `pause`、`resume` 和 `cancel`。同一个提交键重复提交同一请求会返回原任务；相同键和不同请求返回 HTTP 409。想重新生成，请换键。

客户端会将提交键写到标准错误，方便超时后用原键重试。请使用普通任务标识，勿将令牌、密钥或个人信息用作提交键。粘贴令牌和 API 密钥时请去掉空格与换行。

可选环境变量：`SUISEN_PROFILE` 指定语音连接 ID，`SUISEN_URL` 指定服务地址。Java 客户端默认访问 `http://127.0.0.1:8796`，非回环地址要求 HTTPS。

## 分工与边界

```mermaid
flowchart LR
  CLI["Java SDK / CLI"] -->|异步提交、轮询、下载| API
  UI["网页界面"] --> API["Python HTTP API"]
  API --> D{"幂等键 + 请求摘要"}
  D -->|新请求| Q["分段优先队列"]
  D -->|重复| S["已有任务"]
  Q --> W["单工作线程"]
  W --> T["演示 / HTTP / 本地推理"]
  T --> F["段落 WAV 与检查点"]
  F -->|还有下一段| Q
  F -->|全部完成| Z["章节 WAV + ZIP（支持 ZIP64）"]
```

| 入口 | 负责什么 |
| --- | --- |
| [Java SDK](java-client/src/main/java/io/github/rxy13/suisen/SuisenClient.java) | 提交键、类型化任务状态、有限退避、等待截止时间、流式下载与逐条目 ZIP 大小和 CRC32 校验 |
| [任务引擎](app/core.py) | 中文/英文分章、短试听优先、并发去重、已完成段落复用、重启恢复、归档 |
| [模型适配](app/adapters.py) | 演示提示音、语音接口、自选翻译、本地 CustomVoice、规范化为单声道 24 kHz PCM16 |
| [HTTP 服务](app/server.py) | Bearer/浏览器会话鉴权、任务 API、音频 Range 请求与下载 |
| [前端](web/) | 文本导入、模型连接管理、项目进度和试听，无需构建工具 |

### 为什么不让客户端等一条长 HTTP 请求？

语音生成可能比调用方的读超时更久。服务端先落盘并返回 `202`，调用方拿任务 ID 查询。连接断开并不等于任务失败。生成完最后一段后仍有 `merging` 状态，客户端不会把 `done == total` 误当成文件已经可用。

单机单进程设计：进程内锁负责提交去重，磁盘保存任务与进度。重启后未结束任务转为暂停，由用户决定是否继续。**这不是分布式队列，也不保证外部模型只被调用一次**。更多取舍见[设计说明](docs/design.md)。

## 测试

在项目根目录按顺序运行。最后一项会自行启动临时服务，用刚打包的 JAR 验证示例，无需手动提供令牌。

当前套件含 19 项 Python 测试、20 项 Java 测试、1 项前端回归和 1 项跨语言联调。[CI](.github/workflows/ci.yml) 配置了 Ubuntu 和 Windows，使用 Python 3.12、JDK 17、Maven 和 Node.js。音频测试使用临时目录、提示音和合成的 WAV 样本，无需 GPU、模型权重或外部语音服务。

```bash
python -m pip install numpy soundfile
node --test tests/web.test.cjs
python -m unittest discover -s tests -v
mvn -f java-client/pom.xml verify
python tests/java_e2e.py
```

**验证记录**　[基线 `5e31f6e` 的 GitHub Actions](https://github.com/rxY13/text-to-audiobook/actions/runs/50441223914) 通过了当时的 7 项 Python 测试、14 项 Java 测试和提示音联调。后续修复在 Linux 本地通过了 10 项无音频 Python 测试和 17 项 Java 测试。

- 12 次并发同键提交只创建一个任务；改变正文会被拒绝，重启后仍可查到原任务。
- 暂停后重启服务，续做时校验已完成段落没有重写。
- 542,400 字符的合成测试文本分为 3,300 段，核对正文拼接结果。**该数字是分段测试，不是整本语音合成吞吐量。**
- Java 端测试包括 503 退避、401 不重试、非幂等写入不自动重放、超时与损坏归档。跨语言测试启动临时 Python 服务，用 Java CLI 重复提交带 UTF-8 BOM 的文本，暂停、查询、恢复后导出两章，校验 ZIP 和原文。

## 运行注意

这是面向可信单用户的本地工具。默认仅监听回环地址，持有令牌即可管理连接和读取任务。`data/` 中含明文配置、密钥、正文和生成结果，不能公开。不要将 HTTP 端口直接暴露到公网。远程访问请使用受保护的 HTTPS 入口。

项目尚未指定整体许可证。仓库不含模型权重、训练数据或音色授权。可选引擎补丁引用了 HaujetZhao 的 Qwen3-TTS-GGUF，见[上游版本与接入方式](docs/providers.md)和[引擎的 MIT 许可及版权声明](extras/LICENSE.engine)。该声明仅适用于对应的上游内容。
