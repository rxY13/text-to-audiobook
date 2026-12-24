# 接入真实语音

## 最短路径：兼容接口

1. 在项目的 Python 环境执行 `python -m pip install -r requirements-http.txt`。离线演示不需要这一步。
2. 在「模型与连接 → 添加连接」选择兼容 TTS，填写完整的语音生成地址、模型名、音色名和可选 API Key。自建服务可以使用回环地址。
3. 在「语音创作」选中新连接，先生成一句试听。要让 Java 默认使用它，可在「服务设置」修改默认连接，或设置环境变量 `SUISEN_PROFILE` 为对应的连接 ID。

也可使用自定义 HTTP POST 模板，例如：

```json
{"text":"{text}","lang":"{language}","speaker":"{voice}"}
```

上游应直接返回可解码音频，不解析任意服务商的异步任务协议或 JSON 音频 URL。更改接口地址或类型后需重新填写密钥。可选翻译连接使用兼容的聊天补全接口，不开启翻译就直接朗读原文。外部连接可能产生费用。

## 可选：自备本地 CustomVoice 推理包

这条路径需要自己准备兼容环境。项目没有下载、训练、提取或分发角色音色的步骤。建议先通过已有 HTTP 服务接入。

- 本地适配器面向 Windows x64 的 Qwen3-TTS 12 Hz 1.7B CustomVoice 推理导出，不直接接受单个 safetensors 或 LoRA 文件。
- [base_dir 补丁](../extras/engine-base-dir.patch) 针对 [HaujetZhao/Qwen3-TTS-GGUF 的 `engine.py`](https://github.com/HaujetZhao/Qwen3-TTS-GGUF/blob/74feb581bc8cefb835fc608107e857036d7580a1/qwen3_tts_gguf/inference/engine.py)，固定提交为 `74feb581bc8cefb835fc608107e857036d7580a1`。上游采用 [MIT 许可](https://github.com/HaujetZhao/Qwen3-TTS-GGUF/blob/74feb581bc8cefb835fc608107e857036d7580a1/LICENSE)。仓库保留了[上游版权和完整许可声明](../extras/LICENSE.engine)，其范围仅限于相应上游内容。
- 只在引擎**副本**的 `qwen3_tts_gguf` 目录内应用补丁，让该包可从 Python 环境导入，或放到仓库下被忽略的 `vendor/qwen3_tts_gguf/`。
- 请依上游说明准备对应推理依赖、匹配的 llama.cpp b10621 本地库和驱动。GPU 模式会核对 Vulkan 卸载记录与 DirectML 解码后端；没有成功确认就报错，不静默切换到 CPU。
- 以下是协议目录示例，**不是下载链接**。示例中的 ID 需要替换为自己的导出配置。目录在 UI 中可以自行设置。

```text
base/
  pack.json                         {"id":"my-shared-codec"}
  qwen3_tts_decoder.fp16.onnx
  tokenizer.json
voice/
  pack.json                         {"name":"My voice","kind":"custom_voice","base_id":"my-shared-codec","speaker_id":3000}
  qwen3_tts_talker.q5_k.gguf
  qwen3_tts_predictor.q8_0.gguf
  embeddings/
    text_embedding_projected.npy
    codec_embedding_0.npy ... codec_embedding_15.npy
    proj_weight.npy
    proj_bias.npy
```

基础目录复用分词器与解码器，训练导出目录保存 Talker、Predictor 和嵌入表。模型、音色、素材和其他依赖需要分别确认使用与分发权限。本项目尚未指定整体许可证。
