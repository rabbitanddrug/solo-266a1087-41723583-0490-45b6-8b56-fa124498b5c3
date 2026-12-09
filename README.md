# MIDI 排练员截段服务（FastAPI + 自研 MIDI 编解码）

从一首**格式 0、PPQN 计时、单通道**的 MIDI 中，按起止 tick 反复切出独立片段；
单独播放导出文件时，**速度时间线与发声音段与原曲同一段对齐**：

- 导出区间为半开区间 `[start_tick, end_tick)`（**含起点、不含终点**）；
- 在导出文件 tick 0 恢复**起点时刻生效的速度**（起点上若有速度事件，取该事件）；
- **续上跨起点的音**：起点前已发声、跨过起点的音符，在导出 tick 0 补 note-on（保留原力度）；
- **到终点释放仍响的音**：结束于终点或跨过终点的音符，在 `end-start` 处补 note-off；
- 起止边界上的孤立事件（如恰在起点结束的旧音 note-off）按音区间重建，不会产生孤儿事件。

服务用 FastAPI 提供 HTTP API；MIDI 的编解码（含 running status、VLQ、带字节位置的错误）
全部由 `app/midi_codec.py` 自行实现，**运行时不依赖任何 MIDI 库**（`mido` 仅在本机测试中
作为独立回读校验）。

---

## 1. 快速开始（Docker Compose）

```bash
# 在仓库根目录
docker compose up --build
# 服务监听 http://localhost:8000
curl http://localhost:8000/health
# 交互式文档：http://localhost:8000/docs
```

- 容器内数据目录 `MIDI_DATA_DIR=/data`，通过 bind mount 映射到宿主机 `./data`：
  - `data/originals/<file_id>.mid` —— 校验通过后原样落盘的原文件；
  - `data/index/<file_id>.json` —— 落盘的校验索引（事件/音符/速度/字节偏移）；
  - `data/exports/<export_id>.mid` —— 每次导出的独立 MIDI 文件。
- 镜像内已包含 `samples/` 样例与 `scripts/` 脚本。
- 如需改端口：把 `docker-compose.yml` 的 `"8000:8000"` 改成 `"8080:8000"` 等。

> 本仓库的开发/实测沙箱内没有 Docker 二进制与守护进程（也无 root 安装权限），
> 因此 `docker compose up` 未在该沙箱内实际执行；`Dockerfile` 与
> `docker-compose.yml` 已通过 YAML 解析与依赖清单核对，应用本身用相同依赖的
> Python 3.11 虚拟环境以 uvicorn 实测通过（见第 7 节）。在有 Docker 的环境中
> 上述命令即可直接启动；也可用 `scripts/verify_e2e.py --base-url http://localhost:8000`
> 对 Compose 服务跑完整验收。

### 本地直接运行（无 Docker）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或一键自启服务并跑全部端到端检查：
.venv/bin/python scripts/verify_e2e.py --spawn
```

生成/重新生成样例：

```bash
.venv/bin/python scripts/make_samples.py
```

---

## 2. API 用法

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `POST /api/midi` | 上传并校验整轨；成功后保存原文件 + 写索引。兼容 multipart（任意文件字段名，推荐 `file`；异名字段如 `midi` 也会自动取第一个文件）与原始 MIDI body（`Content-Type: audio/midi`）。别名：`/api/upload`、`/upload`、`/midi` |
| `GET /api/midi` | 列出已归档文件（读盘上索引） |
| `GET /api/midi/{file_id}` | 读取某个文件的完整索引 JSON（含 `index_bytes`） |
| `GET /api/midi/{file_id}/original` | 下载原样保存的原 MIDI（字节不变） |
| `POST /api/midi/{file_id}/exports` | 按 `{"start_tick":S,"end_tick":E}` 导出；默认返回 JSON 报告；加 `?response=file` 或 `Accept: audio/midi` 直接返回 MIDI 字节（统计在响应头）。别名 `/api/midi/{id}/export`、`/api/midi/{id}/slice` |
| `GET /api/exports/{export_id}/file` | 下载某次导出的 MIDI 文件 |
| `GET /api/exports` | 列出已生成的导出文件 |

### 2.1 上传（multipart）

```bash
curl -F 'file=@samples/cross_boundary.mid;type=audio/midi' \
     http://localhost:8000/api/midi
```

成功响应（201，字段为最终实测值，ID 每次随机）：

```json
{
  "file_id": "d3d5d0d42884457d",
  "filename": "cross_boundary.mid",
  "status": "archived",
  "size_bytes": 130,
  "midi_format": 0,
  "ppqn": 480,
  "channel": 0,
  "end_tick": 3000,
  "event_count": 23,
  "note_count": 9,
  "tempo_count": 4,
  "index_bytes": 8786,
  "index_path": "/workspace/data/index/d3d5d0d42884457d.json",
  "original_path": "/workspace/data/originals/d3d5d0d42884457d.mid",
  "index_url": "/api/midi/d3d5d0d42884457d",
  "original_url": "/api/midi/d3d5d0d42884457d/original",
  "export_url": "/api/midi/d3d5d0d42884457d/exports"
}
```

`index_bytes` 是索引 JSON **实际写盘后的字节数**（`stat().st_size`）。
原始 body 上传同样支持：

```bash
curl -X POST 'http://localhost:8000/api/midi?filename=song.mid' \
     -H 'Content-Type: audio/midi' --data-binary @samples/cross_boundary.mid
```

### 2.2 导出 `[1200, 2400)`

```bash
curl -X POST http://localhost:8000/api/midi/d3d5d0d42884457d/exports \
     -H 'Content-Type: application/json' \
     -d '{"start_tick": 1200, "end_tick": 2400}'
```

响应（201，摘自最终实测转录）中与统计/对齐相关的字段：

```json
{
  "export_id": "a12e5b11e1e64eb3",
  "file_id": "d3d5d0d42884457d",
  "start_tick": 1200,
  "end_tick": 2400,
  "tick_length": 1200,
  "half_open_interval": "[start, end)",
  "ppqn": 480,
  "baseline_tempo_us_per_quarter": 600000,
  "baseline_bpm": 100.0,
  "tempo_changes_inside": [{"tick": 600, "us_per_quarter": 500000}],
  "exported_note_count": 6,
  "crossing_start_pitches": [64],
  "released_at_end_pitches": [67, 69],
  "export_bytes": 86,
  "index_bytes": 8786,
  "original_bytes_read": 130,
  "original_file_size": 130,
  "download_url": "/api/exports/a12e5b11e1e64eb3/file"
}
```

- `original_bytes_read`：**本次导出时从磁盘实读原轨文件的字节数**。每次导出都重新
  `read_bytes()` 读取归档原文件并重新解码（不是复用内存缓存），因此每次导出都会
  产生该计数；本样例原文件 130 字节，故每次均为 `130`。
- `index_bytes`：源文件索引的盘上字节数（每次导出响应都回带）。

下载导出文件：

```bash
curl -OJ http://localhost:8000/api/exports/a12e5b11e1e64eb3/file
# 或直接让导出接口返回 MIDI 字节（统计在 X-Index-Bytes / X-Original-Bytes-Read 头）：
curl -X POST 'http://localhost:8000/api/midi/d3d5d0d42884457d/exports?response=file' \
     -H 'Content-Type: application/json' -d '{"start_tick":1200,"end_tick":2400}' \
     -o clip.mid -D - | grep -iE 'content-type|x-index|x-original'
```

也可以直接运行 `scripts/curl_smoke.sh [BASE_URL]` 走一遍完整 curl 流程。

### 2.3 坏轨的错误响应（400，带字节位置）

```bash
curl -F 'file=@samples/bad_magic.mid' http://localhost:8000/api/midi
# HTTP 400
{
  "error": "midi_validation_failed",
  "message": "bad header magic: expected b'MThd' at byte position 1, found b'XXXX'",
  "byte_offset": 0,
  "byte_position": 1,
  "expected": "4d546864",
  "found": "58585858",
  "field": "header_magic"
}
```

所有解析错误都是同样的扁平结构：`byte_offset`（0 基绝对偏移）、`byte_position`
（1 基“第几个字节”）、`field`（错误类别）以及上下文（如 `declared_track_end`、
`file_size`、`pitch`、`previous_start_tick` 等）。错误请求不写任何归档文件；
服务无状态，**后续请求照常**（实测在连续拒收 5 个坏样例 + 3 个语义坏文件后，
再次上传与导出均 201/200）。

参数错误：`end_tick <= start_tick` 或 `end_tick > 轨结束 tick` 返回 400；
`tick` 为负数或缺字段由 Pydantic 返回 422；未知/非法 `file_id`、`export_id` 返回 404。

---

## 3. 自研编解码与校验规则（`app/midi_codec.py`）

**读取**

- 严格解析 `MThd`（长度 ≥ 6；`format` 必须为 0；division 最高位为 0 即 PPQN，
  拒绝 SMPTE；PPQN 非 0），随后定位唯一的 `MTrk`。
- VLQ 变长时间/长度，最多 4 字节；越界、超长、截断都报起始字节位置。
- **支持 running status**：状态字节最高位为 0 时沿用上一个通道状态字节；
  meta / SysEx / 实时事件会清除 running status。手写的 running-status 原始字节
  样例在单元测试 `test_hand_crafted_running_status` 中覆盖。
- 事件白名单（其余一律 400 并报状态字节位置）：
  - `0x8n` note-off（2 数据字节）；
  - `0x9n` note-on（2 数据字节；力度 0 按 note-off 处理）；
  - `0xFF 0x51 0x03` 速度（微秒/四分音符，必须 3 字节且非 0）；
  - `0xFF 0x2F 0x00` 轨道结束（必须是轨内最后一个事件）。
  - 拒绝：其他 meta（如轨道名 0x03、拍号 0x58）、SysEx `0xF0/0xF7`、
    CC/Program/PitchBend/Aftertouch 等通道事件、实时状态字节。
- **单通道**：所有音符事件必须位于同一个 MIDI channel（以首个音符通道为准），
  出现第二个通道即在该状态字节位置报错。
- **同音高不重叠**：按事件流顺序维护每个音高的发声状态；同一音高在未收到
  匹配 note-off 前再次 note-on 即拒绝（报错位置为第二个 note-on，附前一音
  起始 tick/字节）；孤儿 note-off、轨结束仍有未闭合音符同样拒绝。
- 轨道长度字段声明的结束位置超过文件大小 → `track_length` 错误，报长度字段
  偏移及 `declared_track_end`/`file_size`；事件数据/meta 数据截断 → 报缺失
  字节位置；缺少 `MThd`/`MTrk` 魔数 → 报魔数所在偏移。
- 只有**整轨完整校验通过**后，路由才会把原文件写入 `data/originals/` 并写索引。

**写入**

- 输出标准 format-0 / PPQN 文件：`MThd`(len=6, format=0, ntrks=1, division=ppqn)
  + 单个 `MTrk`；delta 用 VLQ；自动追加 EOT。
- 写入器同样实现 running status：连续相同状态的通道事件省略状态字节
  （meta 事件后重置），导出的 86 字节样例中即包含 running status 编码，
  已被自研解码器与独立的 `mido` 同时正确回读。

**导出切片算法**（`build_slice`，基于配对后的音符区间而非简单拷贝事件）

1. `baseline = 起点 S 处生效的速度`：取所有 `tick <= S` 的速度事件中最后一个
   （流顺序），默认 500000（120 BPM）；在导出 tick 0 写一条该速度。
   恰好位于 `S` 的速度事件因此被正确“恢复”；`S < t < E` 的速度事件平移到
   `t-S` 原样拷贝；位于 `E` 的速度随排他边界排除。
2. 对每个配对音符区间 `[a,b)` 与 `[S,E)` 求交：
   - `b <= S` 或 `a >= E`：不进入导出（含恰在 S 结束、恰在 E 开始的音）；
   - 输出 note-on 于 `max(a,S)-S`（`a<S` 时即跨起点续音，落在 tick 0）；
   - 输出 note-off 于 `min(b,E)-S`（`b>=E` 时即在终点释放）；
   - 同 tick 的 off/on 顺序用源字节偏移做稳定排序键，保证同音高连奏
     “先 off 后 on”，不会被错误释放。
3. 导出文件重新走自研编码器并落盘 `data/exports/`，返回统计与下载地址。

---

## 4. 随附样例（`samples/`）

生成器：`scripts/make_samples.py`（用本项目自研编码器生成，含 running status）；
期望值：`samples/cross_boundary.plan.json`。

### 4.1 `cross_boundary.mid`（PPQN=480，通道 0，轨结束 tick=3000，130 字节）

速度：`t=0` → 500000 µs/四分（120 BPM）；`t=960` → 600000（100 BPM，
即切点 S=1200 处的生效速度）；`t=1800` → 500000（120 BPM）；
`t=2400` → 750000（80 BPM，恰在终点 E）。

| 音高 | 音符 | 原区间 `[on,off)` | 与切点 `[1200,2400)` 的关系 | 导出区间（相对 tick） |
| --- | --- | --- | --- | --- |
| 60 | C4 | `[0,1200)` v80 | 恰在起点结束 → 边界 off 丢弃 | 不出现 |
| 67 | G4 | `[0,480)` v64 | 完全在起点前 | 不出现 |
| 64 | E4 | `[600,1800)` v70 | **跨起点**，段内 1800 释放 | on@0 v70 → off@600 |
| 60 | C4 | `[1200,1920)` v90 | 与上一个 C4 在 1200 处先 off 后 on 的连奏 | on@0 v90 → off@720 |
| 67 | G4 | `[1200,2400)` v75 | 起点开始、**恰在终点结束** | on@0 v75 → off@1200（终点释放） |
| 72 | C5 | `[1500,2100)` v60 | 段内 | on@300 → off@900 |
| 62 | D4 | `[1800,2280)` v65 | 段内 | on@600 → off@1080 |
| 69 | A4 | `[2100,2700)` v80 | **跨过终点** | on@900 → off@1200（终点释放） |
| 65 | F4 | `[2400,3000)` v55 | 恰在终点开始（排他） | 不出现 |

导出 `[1200,2400)` 的回读结果（自研 codec 与 mido 一致）：

- 速度：`[(0, 600000), (600, 500000)]`；
- 音符：`(60,0,720,90)`、`(62,600,1080,65)`、`(64,0,600,70)`、
  `(67,0,1200,75)`、`(69,900,1200,80)`、`(72,300,900,60)`
  （元组为 `(pitch, on_tick, off_tick, on_velocity)`），导出文件 86 字节。

另外用 `[0,1200)`、`[600,1800)`、`[2400,3000)` 三个区间验证了：
起点速度恢复（t=0/ t=600 两种情形）、内部切点的同音高连奏拆分
（`[600,1800)` 中 C4 为 `(60,0,600,80)` + `(60,600,1200,90)` 不重叠）、
以及恰在 E=2400 的速度变更被排除而其基线速度 750000 被恢复。

### 4.2 坏轨样例（API 实测的字节位置）

| 文件 | 问题 | 响应 `byte_offset` / `byte_position` | `field` |
| --- | --- | --- | --- |
| `bad_magic.mid` | `MThd` 魔数被改成 `XXXX` | 0 / 1 | `header_magic` |
| `bad_track_magic.mid` | 表头正确，轨魔数为 `MXXX`（表头长 14，轨魔数在偏移 14） | 14 / 15 | `track_magic` |
| `bad_track_length.mid` | `MTrk` 长度字段（偏移 18）声明 4096，文件仅 26 字节，声明结束 4118 | 18 / 19 | `track_length` |
| `truncated_event.mid` | note-on 后只有音高字节，缺力度字节（缺失位置偏移 25） | 25 / 26 | `event_data` |
| `truncated_vlq.mid` | delta VLQ 只有续位字节 `0x81` 即到轨尾（VLQ 起始偏移 22） | 22 / 23 | `vlq` |

验证脚本还会在 `data/verify/` 临时生成三类语义坏文件并经 API 拒收：
同音高重叠（`overlapping_note`，offset 27）、双通道（`channel`，offset 27）、
CC 事件（`unsupported_event`，offset 23）。

---

## 5. 落盘布局与统计口径

```
data/
  .gitkeep
  originals/<file_id>.mid      # 上传字节原样保存（先校验、后落盘）
  index/<file_id>.json         # 索引：元信息、轨道边界、全部速度/音符/事件及字节偏移
  exports/<export_id>.mid      # 每次导出独立文件
  verify/                      # 实测产物：回读片段、e2e 报告、日志、curl 转录
```

- **索引字节数 `index_bytes`**：`data/index/<file_id>.json` 写入后 `os.path.getsize`
  的实际字节数；上传响应、`GET /api/midi/{id}`、每次导出报告与
  `?response=file` 的 `X-Index-Bytes` 头都会给出。样例 `cross_boundary.mid`
  当前索引为 **8786 字节**（内容含全部 23 个事件与 9 个音符的偏移；
  文件名长度不同会有几个字节差异）。
- **每次导出实读原轨字节数 `original_bytes_read`**：导出处理中
  `Path.read_bytes()` 实际从 `data/originals/<file_id>.mid` 读到的字节数
  （= 归档原文件大小；样例为 **130**），随后对这批字节重新解码并切片。
  该值出现在每次导出的 JSON 报告与文件模式响应头 `X-Original-Bytes-Read`。

---

## 6. 代码结构

```
app/
  __init__.py
  midi_codec.py   # VLQ、解析器（running status/白名单/单通道/不重叠/字节位置）、写入器、切片算法
  storage.py      # 原文件/索引/导出的原子落盘与列举
  main.py         # FastAPI 路由、错误处理、统计报告、内容协商
scripts/
  make_samples.py # 生成全部样例与期望计划
  verify_e2e.py   # 59 项端到端检查（可 --spawn 自启 uvicorn，也可 --base-url 对接 Compose）
  curl_smoke.sh   # 可复制的 curl 全流程
tests/
  test_codec.py   # 15 个无第三方依赖单元测试
samples/          # 随仓提交的样例 MIDI + cross_boundary.plan.json
Dockerfile
docker-compose.yml
requirements.txt
```

---

## 7. 实测结果

测试环境：Python 3.11.2 虚拟环境（fastapi 0.115.6、uvicorn 0.34.0、
python-multipart 0.0.20、pydantic 2.10.4；另装 mido 1.3.3 仅作独立回读），
Linux x86_64，无 Docker。

1. **单元测试**：`.venv/bin/python -I -m unittest discover -s tests`
   → `Ran 15 tests ... OK`，覆盖 VLQ 边界、手写 running status、
   写入器 running-status 往返、五类字节位置错误、重叠/多通道/非法事件/缺 EOT、
   切片计划与区间参数校验。
2. **端到端**：`.venv/bin/python scripts/verify_e2e.py --spawn`
   → `TOTAL 59  PASSED 59  FAILED 0`，退出码 0；结构化报告在
   `data/verify/e2e_report.json`，完整日志 `data/verify/e2e_final.log`。
   覆盖：健康检查；multipart（含异名字段 `midi`）与原始 body 两种上传；
   索引盘上字节数与响应一致；原文件字节级回取；`[1200,2400)` 导出并用
   **自研 codec + 独立 mido 双路回读**与 `cross_boundary.plan.json` 完全一致；
   `?response=file` 与 JSON 下载字节一致且响应头携带统计；`/slice` 别名；
   `[0,1200)`、`[600,1800)`、`[2400,3000)` 重复导出的对齐与同音高连奏；
   5 个坏样例 + 3 个语义坏文件全部 400 且位置正确；
   **拒收之后再次上传与导出成功**；404/422/区间校验；导出与归档列表。
3. **curl 实操转录**：`scripts/curl_smoke.sh` 对 8000 端口最终代码实跑通过
   （另单独验证了字段名 `midi` 的 multipart 上传与 `/slice` 别名），
   转录存于 `data/verify/curl_transcript_final.txt`（含上面第 2 节的真实响应）。
4. **独立解析器交叉验证**：`mido.MidiFile` 能正常读取 `cross_boundary.mid`
   及所有导出片段（format 0、PPQN 480），并对五个坏样例同样抛 EOFError/
   OSError；mido 重建的音符区间与本项目断言一致。
5. **容器配置核对**：`requirements.txt` 在干净虚拟环境中安装成功；
   `docker-compose.yml` 通过 YAML 解析，服务/端口/卷/健康检查齐备；
   应用导入后注册 17 条路由（含别名）。

### 复现实验

```bash
.venv/bin/pip install -r requirements.txt mido==1.3.3   # mido 仅用于脚本的独立回读
.venv/bin/python scripts/make_samples.py
.venv/bin/python -I -m unittest discover -s tests -v
.venv/bin/python scripts/verify_e2e.py --spawn
# 或先 docker compose up --build，再：
.venv/bin/python scripts/verify_e2e.py --base-url http://127.0.0.1:8000
bash scripts/curl_smoke.sh http://127.0.0.1:8000
```

---

## 8. 设计取舍与未完成项 / 限制

- **事件白名单是刻意的严格子集**：按题意只收 note-on/off、速度、EOT。
  真实 MIDI 中常见的轨道名、拍号、调号、CC、踏板、PitchBend 等会被拒收并
  给出字节位置；如需兼容可在 `midi_codec.py` 的分派处扩展（写入/切片模型
  目前也只建模这四类事件）。
- **“单通道”按全部音符共用一个 MIDI channel 强制**（首个音符通道为准）；
  不同通道的文件会被拒绝。格式 0 本身只有一个 MTrk，但一个轨内仍可含 16 个
  通道，题目要求的单通道由此校验保证。
- **同音高不重叠采用严格配对语义**：同音高必须 off 后才能再 on（同 tick
  按文件顺序 off-before-on 的连奏合法）；孤儿 off、轨末未闭合音符也判为
  错误。零时长音符（同 tick on/off）解析允许，但正常样例未使用。
- **导出范围**要求 `0 <= start < end <= 轨结束 tick（EOT 的绝对 tick）`；
  越界返回 400 而不是静默截断。导出始终生成新的 `export_id` 与新文件，
  不做缓存去重。
- **未做**：上传大小上限/鉴权/多用户配额、导出任务队列（当前为同步生成，
  小文件足够）、SQLite 等额外索引（当前索引即盘上 JSON，满足“建索引也写盘”）、
  容器在本沙箱的真实 `docker compose up` 验证（环境无 Docker/守护进程与
  root 权限；配置已静态核对，应用层已用等价 uvicorn 全量实测）。
- 运行时数据目录 `data/` 已在 `.gitignore` 中忽略（保留 `.gitkeep`）；
  `samples/` 与脚本、测试随仓库提交。
