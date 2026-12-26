# Ricoh GR IV v1.21 CEVA-XM4 DSP Subject AF 阶段总结与材料归档

**归档日期**：2026-12-26  
**仓库与分支**：`/home/syz/dev/gr4-workspace/Ricoh-GRMod`（分支 `feat/dsp-subjectaf`）  
**当前最新测试构建**：`D:\Ricoh GR4 firmware Mod\Ricoh-GRMod\bin\GRMod-0.9.10-ceva.exe`  
**构建校验（SHA-256）**：`3890d6e1ae8e476c2d962b8b4c804def35434ebec04ab6db89fc27228d48a12c`（`21,964,800 B`）

## 1. 阶段核心结论（务实止损视角）

经过 Batch v1–v6 多轮真机烧录与 EXIF/热力图联合分析，**底层硬件与固件链路已 100% 打通且稳定**，但实测也明确暴露了 **K-3 III 原厂权重与半按式交互架构的体验天花板**：

- **已跑通的能力**：CEVA-XM4 DSP 生命周期、零冲突 DRAM 布局、SMP 跨核定时、竖拍重力方向旋转（`0xd8`）、JPEG MakerNote 热力图与遥测落盘全部稳定运行，Batch v6 连续 51 次 DSP 推理 **0 硬件报错**，单次耗时稳定在 ~91 ms。
- **体验落差的真实根因**：
  1. **交互架构无实时预览框**：GRMod `afplain` 在 `Auto-Area AF` 下仅在半按快门瞬间单次触发 DSP 推理并静默注入 `faceGetter`，取景画面中不会持续追踪并绘制 AI 框；用户无法像现代无反那样在按快门前直观看到人脸/猫脸被实时框住。
  2. **K-3 III 56×56 模型的天然上限**：该权重原为单反（Pentax K-3 III）的 30.7 万像素 RGBIr 测光传感器设计，用于给 101 点相位对焦提供粗粒度区域先验。搬到 GR IV 后，全身/竖拍人像热力峰值偏向面积更大的躯干而非头部，对静态平面猫图泛化极弱，且低分辨率易受高饱和背景（如大片红玫瑰）干扰。
  3. **原厂跟踪 AF 机制差异**：GR IV 原厂跟踪 AF 属于传统模板/色块匹配，半按锁住小框纹理后做局部搜索，不具备语义理解与丢失后按类别重挂（Re-ID）能力。

## 2. 已完成的工程修复与验证记录

| 修复项 | 根因定位 | 改动内容 | 验证结果 |
| :--- | :--- | :--- | :--- |
| **SMP 跨核假超时** | RTOS 任务在多核间迁移导致 `PMCCNTR` 直接相减出现跳变误判超时 | `dsp_subject_net.c` 改为增量累计周期并忽略 `>= 16M` 跨核跳变，辅以 `DSP_POLL_MAX_ITERS` 兜底 | Batch v5（83 runs）与 Batch v6（51 runs）均 **0 DSP 报错**，耗时稳定 ~91.1 ms（~40.35M cycles） |
| **无目标中心假框** | 无主体时误回退中心框 | 明确无有效峰时返回 `SUBJ_BLANK` (`err=7`)，不注入伪造中心框 | Batch v5 / v6 无主体帧均干净返回 `box=None` |
| **竖拍方向始终为 0** | 旧偏移 `0x7da` 经反汇编实为 `GetLiveViewStillAspect`（3:2 画幅恒返回 `0`） | 反汇编定位真 `GetCameraOrientation`（`0x536c780c -> 0x5377be40 -> 0x53782538`），将 `V121_ORIENT_LIVE_OFF` 改为 `0xd8`（`0=U, 1=L, 2=D, 3=R`） | Batch v6 3 张竖拍（`R0000188–190`）**3/3 准确读取 `orient=1, diag=0x01`** |
| **热力图坐标对齐核验** | 怀疑横拍框偏离系硬件 X 偏移导致 | 逐像素比对 28×19 RGB 亮度与 56×38 Ch1 热力图叠加 | 对齐误差在 1–2 px 内，**无硬件坐标偏移 Bug**；偏移来自模型对躯干/红花的高响应 |
| **自动化单测与固件打包** | 需确保每次修改同步覆盖模拟测试与 Windows 补丁工具 | 更新 `dsp_mock.py`、`test_dsp_subjectaf.py`，重编 `subjectaf-code.ts`（`28,512 B`）与 `GRMod-0.9.10-ceva.exe` | `test_dsp_subjectaf.py` **8/8 PASS**，`test_plain_units.py` **11/11 PASS** |

## 3. Batch v6（`R0000184`–`R0000190`）真机实拍数据归档

**测试素材目录**：`/home/syz/dev/gr4-workspace/test_assets/2026-12-26_af_test_v6/`  
**共同遥测状态**：`ver=2`、`focusMode=AutoArea`、`aiFrame.placedForThisHalfPress=False`、DSP 总计 51 次运行 0 报错。

| 文件名 | EXIF 方向 | DSP 方向 (`diag`) | `r1` / `cnt` / `err` | `aiUsed` (`score`) | 提示音 | 绿框与热力图视觉核验 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `R0000184.JPG` | 横拍 (`1`) | `orient=0` (`0x00`) | `73` / `5` / `0` | `True` (`0.71`) | `swapped` | 绿框 `(31.4, 13.7, 41.8, 27.4)` 落在左上角红玫瑰，右侧人脸无激活 |
| `R0000185.JPG` | 横拍 (`1`) | `orient=0` (`0x00`) | `255` / `0` / `7` | `False` (`None`) | 原厂音 | 平面猫立牌，热力图全黑，完全未检出 |
| `R0000186.JPG` | 横拍 (`1`) | `orient=0` (`0x00`) | `16` / `38` / `0` | `False` (`None`) | `swapped` | 人物头/胸/腰均有热力激活，`boxId=39` 与 `usedBoxId=38` 快门时序错位 |
| `R0000187.JPG` | 横拍 (`1`) | `orient=0` (`0x00`) | `199` / `0` / `7` | `False` (`None`) | 原厂音 | 侧身人物略近，热力图几乎全黑，未过阈值 |
| `R0000188.JPG` | 竖拍 (`8`) | `orient=1` (`0x01`) | `6` / `93` / `0` | `True` (`0.98`) | `swapped` | 方向正确、人物激活极强；绿框 `(27.0, 11.0, 46.8, 37.0)` 落在灰色躯干而非头部 |
| `R0000189.JPG` | 竖拍 (`8`) | `orient=1` (`0x01`) | `8` / `99` / `0` | `True` (`0.97`) | `swapped` | 同上；绿框 `(32.2, 20.0, 52.0, 46.0)` 落在腰背处 |
| `R0000190.JPG` | 竖拍 (`8`) | `orient=1` (`0x01`) | `44` / `41` / `0` | `True` (`0.83`) | `swapped` | 竖拍猫立牌；方向正确，但绿框 `(27.3, 8.3, 45.1, 34.2)` 落在紫色招牌左上角，未框中猫头 |

## 4. 代码、构建与测试材料清单

### 核心源码与构建文件（`Ricoh-GRMod` / `feat/dsp-subjectaf`）
- `core/src/fw/gr4v121/aspect/subjectaf-code.ts`（`28,512 B`，SHA-256 `e7da5324ff36ca222adedc503f874fd6a6a91d0c1a6bacc1e0aa2bb13b364812`）
- `tools/gr4v121/afplain/runtime/dsp_subject_net.c`
- `tools/gr4v121/afplain/runtime/runtime.c`
- `tools/gr4v121/afplain/runtime/diag_attach.h`
- `tools/gr4v121/afplain/metadata/read_dsp_dump.py`
- `tools/gr4v121/afplain/evaluation/dsp_mock.py`
- `tools/gr4v121/afplain/evaluation/test_dsp_subjectaf.py`
- `tools/gr4v121/afplain/evaluation/test_plain_units.py`

### 关键构建与测试路径备忘
- **Python 虚拟环境**（`gen.py` 依赖 `elftools`）：`/home/syz/dev/gr4-workspace/.venv/bin/python`
- **基准固件输入**（`build.ts` 需使用 v1.21）：`gr4_v121_fwdc248b.bin`
- **测试构建输出**：`/home/syz/dev/gr4-workspace/out/v121-dsp-mvp`
- **Windows 打包路径**：`npm -w ui run build` → `./shell/build.sh windows` → 产物位于 `shell/dist/GRMod.exe`，同步复制到 `D:\Ricoh GR4 firmware Mod\Ricoh-GRMod\bin\GRMod-0.9.10-ceva.exe`
- **测试素材归档**：`/home/syz/dev/gr4-workspace/test_assets/2026-12-26_af_test_v6/`

## 5. 下一步“务实止损 / 交互验证”行动清单

1. **代码仓归档（已完成）**
   - 本归档文档落盘至 `Ricoh-GRMod/docs/GR4_CEVA_DSP_SubjectAF_Archive_2026-12-26.md`，并在 `feat/dsp-subjectaf` 分支固化基线提交。
2. **最小成本交互与定位验证（验证上限，不盲目堆工时）**
   - **锁头偏移修正**：在 `scan_heatmap_k3` 中保留 Ch1 连通域后，沿当前 `orient` 对应的重力“上方”取热力块上沿 1/4 区域作为对焦框，直接检验能否把 `R0000188/189` 的躯干框拉回人物头部。
   - **LiveView 实时可见性验证**：评估在现有 GRMod 架构下启用后台低频（5–8 Hz）推理 + OSD 实时预览框的改动成本，并补充 3–5 张**真实近景人脸（头部占画面 15%–30%）与真猫实拍**，确认 K-3 III 权重在真实 3D 主体上的实用边界。
3. **止损决策门槛**
   - 若“上沿锁头 + 实时预览框”在真实人像街拍中已有明显可用价值，则作为 CEVA-XM4 v1 实用版封版；
   - 若核心刚需仍是高准确率猫脸/人脸识别，则停止在 K-3 III 56×56 权重上继续调参，转入独立评估“自研轻量 INT8 双类检测模型（人头 + 宠物头）”的算力与工期。
