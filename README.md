# 小A —— 本地离线中文语音助手

全程离线：语音识别 + 对话 + 语音合成全都在你电脑上跑，不联网、不注册、不要 API Key。

- **识别**：[faster-whisper](https://github.com/SYSTRAN/faster-whisper)（small 模型，~300MB）
- **对话**：[Qwen2.5](https://qwenlm.github.io/) + [llama.cpp / llama-server](https://github.com/ggml-org/llama.cpp)（CPU 版，~2GB）
- **合成**：Windows 自带 SAPI（Huihui 中文音色）

可选外接：ESP32-S3 对讲板（按一下说话，松开结束）。没有板子也能直接回车说话。

---

## 目录结构

```
pc/
├── assistant.py          主程序
├── local_ai.py           Whisper / llama-server / SAPI 三件套
├── memory.py             长期记忆（JSONL）
├── reminder.py           口语化提醒 + Windows 计划任务
├── notes.py              笔记
├── music.py              本地音乐
├── web.py                联网检索（可选，不开就跳过）
├── remote.py             远程访问（HTTP + Token，可选）
├── config.example.json   默认配置（首次启动自动生成 config.json）
├── config.json           你的配置（首次启动生成）
├── requirements.txt      Python 依赖
├── 启动.bat              启动程序
├── 一键安装.bat          安装依赖
├── llama/                llama.cpp 工具链（自带）
│   └── llama-server.exe
└── models/               模型文件（需要自己下载，见下）
    ├── qwen2.5-3b-instruct-q4_k_m.gguf
    └── faster-whisper-small/   （首次启动自动下载）
```

---

## 一、软件要求

- **Windows 10 / 11**（SAPI 在老版本上没有 Huihui 中文音色）
- **Python 3.10 或更高** —— https://www.python.org/downloads/
  - 安装时**务必勾选 "Add Python to PATH"**
  - 64 位版本

可选：
- [Tailscale](https://tailscale.com/) —— 有了它远程访问才会暴露 Tailscale 内网地址，否则只监听本机 127.0.0.1
- ESP32-S3 开发板 + USB 数据线 + 3.3V 供电（串口对讲）

---

## 二、安装步骤

### 1. 解压 & 装依赖

双击 `一键安装.bat`，它会：
- 检查 Python
- 创建 `.venv` 虚拟环境
- 从 `requirements.txt` 装依赖（numpy、soundcard、faster-whisper、jieba、miniaudio …）

如果装 soundcard 报错：
```cmd
pip install pipwin
pipwin install soundcard
```

如果在国内建议用清华镜像：
```cmd
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### 2. 下载模型

**对话模型（必须）：**
- 推荐 3B 版：https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF → 下载 `qwen2.5-3b-instruct-q4_k_m.gguf`（约 2GB）
- 低配电脑用 1.5B：https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF → `qwen2.5-1.5b-instruct-q4_k_m.gguf`（约 1GB）

文件放到 `pc\models\` 下。1.5B 更快但脑子笨一点，3B 更会聊天但略慢。

**识别模型（首次启动自动下载）：**
faster-whisper-small（约 300MB）—— 程序启动时如果发现 `models\faster-whisper-small\` 不存在，会自动从 HuggingFace 下载。需要**首次启动时联网**一次，之后完全离线。

如果离线环境，也可以提前把 small 模型解到那个目录下（任意来源都行）。

### 3. 运行

双击 `启动.bat`。首次运行会自动生成 `config.json`。

想先不通模型只跑通音频链路：
```cmd
启动.bat --mock
```

想看程序能看到哪些音频设备（定位"找不到设备"问题时很有用）：
```cmd
启动.bat --devices
```

不想接板子，直接用回车当对讲键：
```cmd
启动.bat --no-serial
```

---

## 三、配置（config.json）

首次启动自动生成，常用项：

```jsonc
{
  "audio": {
    "input_device": "default",    // 输入设备名的子串匹配；"default"=系统默认
    "output_device": "default",    // 同上；写 "QCY-T13" 就是找这个耳机
    "record_rate": 16000,
    "max_record_seconds": 30
  },
  "models": {
    "llm_path": "models/qwen2.5-3b-instruct-q4_k_m.gguf",
    "whisper_dir": "models/faster-whisper-small",
    "n_threads": 10,               // CPU 核数，小一点就减
    "n_ctx": 2048,                 // 对话上下文长度
    "llm_port": 18080              // llama-server 内部 HTTP 端口，被占了就换
  },
  "llm": {
    "name": "小A",
    "web": true,                   // 允许联网检索（关掉就完全不发请求）
    "max_history_turns": 6
  },
  "tts": {
    "voice": "Huihui",             // SAPI 音色，精简版 Windows 可能没有
    "rate": 300                    // 语速，200≈正常说话
  },
  "serial": {
    "port": "auto",                // "auto"=自动找 ESP32-S3；或写 COM10
    "baud": 115200
  },
  "remote": {
    "enabled": true,               // 远程 HTTP 接口
    "bind": "auto",                // "auto"=Tailscale IP 优先，否则 127.0.0.1
    "port": 18765,
    "token": "..."                 // 首次自动生成
  },
  "music": {
    "enabled": false               // 默认关，避免没装网易云时报错
  }
}
```

### 找不到 Huihui 音色？

程序会列出系统里所有 SAPI 音色（可以用声音设置里的"语音"标签看），把 voice 字段改成其中之一，比如 "Microsoft Yaoyao"。

### 怎么选音频设备？

1. 插上耳机/麦克风
2. `启动.bat --devices` 列出来所有设备名
3. 复制设备名里的一段（比如 "QCY-T13"）填到 config.json 的 input_device / output_device
4. 填 "default" 就用系统默认（最省事）

---

## 四、ESP32-S3 对讲板（可选）

硬件：ESP32-S3 开发板、3.3V / 5V 供电、按键接 BOOT 脚 + GND。

板子要烧录的固件（项目里没有，需要你自己烧）—— 串口协议简单：按键按下时发 `{"ev":"ptt","state":"down"}\n`，松开时发 `{"ev":"ptt","state":"up"}\n`。

程序自动识别 USB 芯片（CH340 / CP210x / ESP32-S3 原生），不用手动选 COM 口（设 "auto"）。

不接板子直接 `启动.bat --no-serial` 也行，控制台回车 = 按下/松开。

---

## 五、远程访问（可选）

config.json 里 `remote.enabled = true` 会在本地开一个 HTTP 服务：

- 没 Tailscale：只监听 127.0.0.1，只能本机浏览器打开 `http://127.0.0.1:18765`
- 有 Tailscale：自动暴露 Tailscale 内网 IP（100.x），手机/另一台电脑连 Tailscale 后也能访问
- 打开后先粘贴 config.json 里的 `remote.token` 才能用

---

## 六、常见问题

**Q: 启动后提示"找不到对话模型"**
A: 下载 gguf 文件放到 `models\` 下，文件名和 config.json 里的 llm_path 对得上。

**Q: 首次启动提示找不到 faster-whisper-small 目录**
A: 让它联网自动下，或者手工解一个到 `models\faster-whisper-small\`。

**Q: soundcard 装不上**
A: 升级 pip（`pip install -U pip setuptools wheel`）再装。还不行：`pip install pipwin && pipwin install soundcard`。

**Q: 启动后"没找到 X-T13"**
A: 耳机没连。要么连好再启动，要么改 config.json 里的 input_device / output_device 为 `"default"`。

**Q: llama-server 启动失败**
A: 看 `models\llama-server.log`。常见原因：模型文件损坏（重下）、端口被占（改 models.llm_port）、内存不够（换 1.5B 模型）。

**Q: 端口 18080 被占**
A: 改 config.json 里 models.llm_port 成别的（比如 18081），或者任务管理器结束 llama-server.exe。

**Q: 没有 Huihui 音色**
A: Windows 设置 → 时间和语言 → 语音 → 管理语音 → 添加。精简版 Windows 可能没有，用 "Microsoft Yaoyao" 替代。

**Q: 音乐功能报错"没找到网易云"**
A: music.enabled 改成 false，或者装网易云音乐客户端（可选功能，不影响助手本身）。

**Q: 程序一闪而过**
A: 去掉 `启动.bat` 里的 `pause`，手动命令行运行 `python assistant.py` 看报错。

---

## 七、开源协议

**需要你自己拍板的事（发布前先定）：**
- 代码本身：MIT / GPL / Apache？
- 模型文件：Qwen2.5 是 Apache 2.0（可商用），Whisper 是 MIT（可商用）
- SAPI / comtypes / soundcard / faster-whisper / llama.cpp 各自的许可证见其主页

当前代码里没有 LICENSE 文件。建议补一个 MIT LICENSE 先占位。

**已知的外部资源：**
- `llama/` 目录内置的 llama.cpp 工具链 —— MIT
- `requirements.txt` 里所有 Python 包都是开源的（BSD/MIT/Apache 为主）

---

## 八、程序自己"记住"你

每次对话会追加到 `memory\history.jsonl`，下次启动载入，作为"长期记忆"让它聊起以前的事。

要清空所有记忆：直接删这个文件（备份在 memory 目录下自动生成 .bak-YYYYMMDD）。

要备份：拷整个 memory 目录就行。

---

Enjoy. 全程离线，没有账号，没有数据上传。
