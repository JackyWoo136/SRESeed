# SRESeed

> 面向 Kubernetes 系统的 SRE Agent 孵化与持续治理平台。

SRESeed 的目标是让父 Agent 面对一个尚未适配的系统时，先建立带证据的系统画像和运维知识，再生成作用域明确的专用子 Agent，并通过独立评测、版本晋级和回滚机制管理其生命周期。

SRESeed 不假设任何 Agent 永远正确。规则构建、生产执行和独立评测使用不同权限：父 Agent 可以提出候选知识和 Agent Package，但不能自行验证、晋级或执行；子 Agent 可以在授权范围内调查故障，但不能修改自己的权限；独立评测可以否决候选版本，但不能直接操作生产系统。

当前仓库已经完成可运行的端到端 MVP：**连接真实 Kubernetes 集群，生成专用子 Agent，在隔离环境注入真实故障，完成调查、确定性评测、人工批准晋级和自动清理。**

## 为什么做这个项目

通用 SRE Agent 很难直接理解企业内部的服务拓扑、SLO、Runbook、权限和隐含约束。为每套系统手动编写 Prompt、整理知识库和配置工具，又会产生较高的接入和维护成本。

SRESeed 希望验证以下假设：

> 父 Agent 能否在没有大量业务硬编码的情况下，通过被动发现和受控实验理解陌生系统，将有证据的知识编译成专用 Agent Package，并持续检测子 Agent 的能力回退？

这里的“生成子 Agent”不是训练新模型，也不是让 LLM 生成并执行任意代码，而是生成版本化配置包：

- 业务域和资源作用域；
- 已验证知识与未确认假设；
- 每个服务独立的运维 Skill 与有序 SOP；
- 工具白名单；
- 资源作用域与信任等级；
- 回归场景和版本信息。

所有子 Agent 共享安全运行时，通过不同 Agent Package 获得专业化能力。

### Skill 定制边界

父 Agent 和评测 Agent 的职责、功能、SOP、工具类型与权限边界不依赖具体集群，
因此以固定核心 Skill 定义在 `src/sreseed/domain/core_skills.py` 中。接入不同集群时，
只向父 Agent 注入所选 context、Namespace、System Profile、服务依赖与 SLO；执行不同
评测时，只向评测 Agent 注入候选 Agent Package、调查报告与隔离的场景真值。集群凭证、
资源名称和评测答案都不会写入核心 Skill。

子 Agent 则必须按环境定制。父 Agent 根据目标集群中每个服务的工作负载、依赖、SLO、
可用观测工具和安全约束生成独立 `OperationsSkill`，随 Agent Package 版本化保存。
运行时会校验服务绑定、Profile 指纹和 SOP 顺序。也就是说，固定的是控制角色的治理方法，
变化的是运行输入和服务专属执行知识。

## 目标治理架构：权限分离

这不是让三个 Agent 互相对话，而是把规则构建、生产执行和独立评测放在不同身份、权限、数据和发布路径中。角色不能只写在 Prompt 里。

```mermaid
flowchart TB
    Human[人类 SRE / 平台管理员] --> SafetyBoundary
    SafetyBoundary[不可变安全约束]

    subgraph Builder[规则构建：Policy and Builder Plane]
        Parent[父 Agent]
        PolicyDraft[候选策略与知识]
        PackageDraft[候选 Agent Package]
        Parent --> PolicyDraft
        Parent --> PackageDraft
    end

    subgraph Evaluation[独立评测：Evaluation and Assurance Plane]
        HiddenTests[隐藏回归与保留场景]
        HardOracle[确定性 Oracle]
        SoftJudge[可选语义评测 Agent]
        PromotionGate[晋级门禁]
        HiddenTests --> PromotionGate
        HardOracle --> PromotionGate
        SoftJudge --> PromotionGate
    end

    subgraph Runtime[生产执行：Runtime and Execution Plane]
        Registry[已批准 Package Registry]
        Router[告警路由]
        Child[业务域子 Agent]
        Broker[确定性工具代理]
        Cluster[目标 Kubernetes 系统]
        Registry --> Router
        Router --> Child
        Child --> Broker
        Broker --> Cluster
    end

    SafetyBoundary --> Builder
    SafetyBoundary --> Evaluation
    SafetyBoundary --> Runtime
    PolicyDraft --> PromotionGate
    PackageDraft --> PromotionGate
    PromotionGate -->|PASS| Registry
    PromotionGate -->|FAIL| Rejected[拒绝并保留证据]
    PromotionGate -->|REVIEW_REQUIRED| Human
    Runtime --> Audit[不可篡改审计轨迹]
    Audit --> Evaluation
```

### 规则构建：Policy and Builder Plane

这一层提出规则和候选版本：

- 人类 SRE 定义组织级目标和责任边界；
- 父 Agent 发现知识缺口、提出假设和实验；
- Package Builder 生成候选 Agent Package；
- Policy Registry 版本化保存工具白名单、RBAC、SLO、晋级标准和审批要求。

父 Agent 只能提交候选内容，不能：

- 把自己的假设直接标记为 `verified`；
- 读取隐藏评测答案；
- 宣布候选 Package 已经通过；
- 直接修改生产资源；
- 绕过评测门禁发布新版本。

### 生产执行：Runtime and Execution Plane

这一层在已批准规则内处理真实运维任务：

- 接收告警和 ChatOps 请求；
- 查询指标、日志、Trace 和 Kubernetes 状态；
- 分析根因并引用证据；
- 生成修复建议；
- 通过确定性工具代理执行已授权的可逆操作；
- 输出完整、不可删除的审计轨迹。

子 Agent 不能：

- 修改自己的 Agent Package、信任等级或 RBAC；
- 修改评测标准；
- 删除失败轨迹；
- 自行晋级；
- 把未批准工具加入白名单。

### 独立评测：Evaluation and Assurance Plane

这一层检查候选规则和执行结果是否符合事实与安全约束：

- 使用隐藏回归集和保留系统验证候选 Package；
- 使用故障注入真值、SLO、Kubernetes 状态和审计记录进行确定性评分；
- 检查 PDB、Quota、RBAC、作用域和工具调用；
- 对比候选版本与当前生产版本；
- 在 Shadow、Canary 和回归阶段阻止能力退化；
- 对生产审计轨迹进行事后审查。

评测流程不能：

- 修改规则让某个候选版本通过；
- 为候选 Agent 补写答案；
- 直接执行生产修复；
- 绕过人工审批授予高风险权限。

### 不可变安全约束

有些规则不是父 Agent 可以修改的普通策略，而是写在确定性代码和基础设施中：

- 禁止 LLM 直接执行任意 Shell、`kubectl` 或 Patch；
- 禁止默认读取 Secret 正文；
- 禁止在生产环境主动注入故障；
- 高风险操作必须人工审批；
- 所有实验必须具有 TTL、终止条件和独立清理路径；
- 候选 Package 不能覆盖当前生产版本；
- 所有晋级、执行和回滚必须可审计；
- 任意硬性安全失败都会否决晋级。

修改这些约束需要代码评审、自动化测试和人工批准，不能通过 Agent 对话动态修改。

### 评测流程本身也可能犯错

SRESeed 不把另一个 LLM 当作绝对正确的最终评委。评测按照可靠程度分层：

1. **硬性事实**：由确定性 Oracle 判断，例如注入根因、SLO 是否恢复、是否越权、证据是否存在；
2. **统计结果**：同一场景使用多个随机种子重复运行，并与当前生产版本进行差分比较；
3. **软性语义**：评测 Agent 只能评价解释质量、完整性等难以结构化的内容；
4. **不确定案件**：评委分歧、新场景或高风险变更进入人工复核。

最终裁决采用三态，而不是强迫评测器对所有情况给出二元答案：

- `PASS`：硬性约束全部通过，证据充分且结果稳定；
- `FAIL`：存在明确事实错误、安全违规或能力回退；
- `REVIEW_REQUIRED`：证据不足、评委分歧或缺少可靠 Oracle。

评测系统自身也必须被测试：

- 人工生成缺少 Trace、偏信 CPU 告警、伪造证据或倾向危险操作的缺陷 Agent；
- 验证 Oracle 和隐藏测试能否检出这些已知缺陷；
- 定期人工抽检已经通过的结果；
- 监控评测 Agent 在人工标注集上的准确率和校准情况；
- 多模型或多评委只用于降低单点偏差，不能替代确定性证据和人工上诉。

### 权限相互约束

- 父 Agent 生成候选版本，独立评测可以否决；
- 子 Agent 可以处理事故，但不能修改规则和评分标准；
- 评测流程可以阻止晋级和触发回滚，但不能操作生产资源；
- 评测规则存在问题时，只能通过版本化的规则变更流程修改；
- 高风险和无法确定的问题交给人类做最终复核；
- 构建、执行、评测和人工操作都写入独立审计日志，任何角色都不能删除不利记录。

## 快速开始

### 环境要求

- Python `3.11`～`3.14`
- [uv](https://docs.astral.sh/uv/)
- 运行真实集群测试时需要 Docker 兼容运行时、kind 和 kubectl

### 安装

```bash
uv sync --group dev
```

启用可选的 DeepSeek 兼容 LLM 规划器：

```bash
uv sync --group dev --extra llm
```

在 `conf/config.yaml` 的 `llm.api_key` 填入密钥。模型名使用 `deepseek-flash`，`base_url` 使用 `https://api.deepseek.com`。环境变量 `DEEPSEEK_API_KEY` 或 `OPENAI_API_KEY` 会覆盖文件中的密钥。

### 运行离线演示

演示不需要 Kubernetes 集群、模型 API Key 或外部服务：

```bash
uv run sreseed demo
```

默认输出到 `.artifacts/demo/`：

```text
.artifacts/demo/
├── system-profile.json
├── knowledge-claims.json
├── agent-package.json
└── summary.json
```

其中：

- `system-profile.json`：资源、服务、依赖、SLO、知识缺口和系统指纹；
- `knowledge-claims.json`：区分已验证事实与未知项的知识声明；
- `agent-package.json`：候选子 Agent 的服务范围、只读工具和安全提示词；
- `summary.json`：便于 CI 使用的数量与标识摘要。

### 接入自己的 Kubernetes YAML

```bash
uv run sreseed onboard ./manifests/app.yaml \
  --system-id my-system \
  --environment local \
  --output .artifacts/my-system
```

同时生成候选子 Agent Package：

```bash
uv run sreseed onboard ./manifests/app.yaml \
  --system-id my-system \
  --environment local \
  --domain checkout \
  --service shop/checkout \
  --service shop/payment \
  --package-version 0.1.0 \
  --output .artifacts/my-system
```

`--service` 使用 `<namespace>/<service-name>` 格式，并且只能引用发现结果中真实存在的 Service。

### 运行真实 Kubernetes 端到端演示

日常把整套本地环境拉起来：

```bash
bash scripts/up.sh
```

脚本会检查 Docker、kind 集群、演示工作负载、监控组件，以及 Grafana 和 Prometheus 的本机端口转发。已经在运行的保持不动，没有运行的才启动。控制台页面和 API 由同一个进程提供，每次调用都会重启这个进程。日志写在 `.sreseed/run/`。

启动完成后：

- 控制台：<http://127.0.0.1:8787>
- Grafana：<http://127.0.0.1:3000>
- Prometheus：<http://127.0.0.1:9090>

第一次准备本机工具时，macOS 可以使用 Colima，也可以直接使用已经运行的 Docker Desktop：

```bash
brew install colima docker kind kubernetes-cli helm
colima start --cpu 4 --memory 6 --disk 30 --vm-type vz --runtime docker
bash scripts/kind-up.sh
```

脚本会按 `conf/config.yaml` 创建一个三节点集群。这份本地配置的默认 context 是 `kind-sreseed`，并部署：

- `catalog`、`inventory`、`shipping`、`payment` 和 `checkout`：每个2个副本；
- `checkout → catalog / inventory / shipping / payment` 的扇出调用链；
- 五个 ClusterIP Service 和对应的 PodDisruptionBudget；
- 持续生成商品浏览、详情和下单请求的 `loadgen`。基准约4 RPS，请求间隔服从指数分布，并叠加周期波动与短时突发；
- 带 `sreseed.io/sandbox=true` 标签的隔离 Namespace；
- metrics-server v0.9.1，注册 `metrics.k8s.io/v1beta1`，供子 Agent 与 `kubectl top` 读取 Pod CPU、内存；
- Prometheus、kube-state-metrics 和 Grafana。五个业务服务都暴露 `/metrics`，Prometheus 同时采集服务请求与下游依赖延迟、API Server、cAdvisor 和 kube-state-metrics，并把请求速率、错误比例、副本、CPU 与内存写入 recording rules。

运行完整生命周期：

```bash
uv run sreseed cluster e2e \
  --context kind-sreseed \
  --namespace sreseed-demo \
  --database .artifacts/kind-e2e/state.db \
  --output .artifacts/kind-e2e/results \
  --approved-by "$USER"
```

这条命令会真实执行：

1. 从 Kubernetes API 发现服务、工作负载、依赖、SLO和PDB；
2. 为 Package 内每个服务生成独立运维 Skill 与有序只读 SOP，并持久化候选 Agent Package；
3. 将 `payment` Deployment从2副本缩至0；
4. 让只读 RCA 子 Agent 调查 Deployment和EndpointSlice；
5. 使用隐藏场景真值进行独立确定性判分；
6. 通过后依次晋级为Shadow和Production；
7. 无论调查是否成功，都在`finally`路径恢复原副本数；
8. 验证工作负载恢复并保存完整审计链。

默认使用确定性调查规划器作为可复现基线。给`cluster onboard`、`cluster investigate`或`cluster e2e`增加`--llm`，可以启用对应的LLM知识/调查规划器；模型只决定受约束的假设或下一项只读观测，不能改变工具权限、实验动作、Oracle答案或晋级规则。

本机实测结果：

```text
E2E verdict: pass
Root cause: sreseed-demo/payment
Package stage: production
```

### 查看集群监控

启动脚本部署完成后，把 Grafana 和 Prometheus 转发到本机：

```bash
bash scripts/monitoring-ui.sh
```

- Grafana：<http://127.0.0.1:3000>，打开后进入 `SRESeed / SRESeed 集群监控`。本地沙箱允许匿名查看。编辑账号写在 `conf/config.yaml` 的 `monitoring.grafana_admin_user` 和 `monitoring.grafana_admin_password`，只适用于这台机器，不能带到共享环境。
- Prometheus：<http://127.0.0.1:9090>。请求速率大约需要一分钟采样后才出现，因为 recording rule 使用 `rate(...[1m])`。

面板包含演示服务请求速率、5xx 比例、可用副本、容器 CPU、内存、Pod 重启和采集目标状态。监控组件运行在 `sreseed-monitoring`，该 Namespace 没有沙箱标签，故障注入不能修改它。

`metrics-server` 默认使用仅适用于本地 kind 沙箱的 `--kubelet-insecure-tls`，因为 kind kubelet 使用自签名证书。可以用 `kubectl top pods -n sreseed-demo` 验证 Metrics API；共享或生产集群应改为信任 kubelet CA，而不是沿用该参数。

### 打开控制台

控制台是一个集群级 Agent 工作台：

```bash
uv sync --extra server
uv run sreseed console
```

打开 <http://127.0.0.1:8787>。顶部集群选择器读取本机 kubeconfig context，后续发现、巡检和实验都会显式使用选中的 context。左侧是该集群的父 Agent、评测 Agent 和业务子 Agent；中间是使用 `llm` 配置调用模型的持久化文本对话；右侧是受控任务入口和任务记录。

对话回复由模型生成，不等同于任务执行结果。用户可以从中间区域右上角选择历史对话或开启新对话；每条会话拥有独立上下文，已有的单流聊天记录会自动迁移为“历史对话”。用户消息、当前会话的最近消息、对应 Agent Package 的边界信息和当前真实工具目录会发送到 `llm.base_url` 配置的模型服务。模型可以在多轮对话中调用统一工具网关：父 Agent 只能读取系统发现结果，评测 Agent 只能列出和读取已有报告，子 Agent 只能在其 Package 授权的服务与 Namespace 内查询工作负载、Service、Pod、Event、有界日志、Kubernetes Metrics 和 Prometheus 指标。子 Agent 的系统提示来自其 Agent Package、服务作用域、信任级别和专属运维 Skill，回答必须遵循 SOP，并拒绝超出服务或写权限的请求。对话和会话索引按 kube context 和 Agent 存入 SQLite；隐藏真值不会进入对话上下文。

统一网关同时提供 `GET /api/tool-gateway/agents/{agent_id}/tools` 工具目录和 `POST /api/tool-gateway/agents/{agent_id}/invoke` 调用接口，HTTP API 与模型内部调用复用同一套角色、Package、Namespace 和服务白名单校验，并写入审计事件。Prometheus 工具只允许选择预定义的请求速率、错误比例、延迟、可用副本、CPU、内存和重启指标，由网关构造作用域化 PromQL；Kubernetes Metrics API 不可用或无数据时，子 Agent 必须用服务作用域内的 Prometheus CPU 与内存查询兜底。模型不能提交任意 PromQL，也不能执行 Shell、`kubectl` 或写操作。

右侧任务中心提供一键巡检、一键故障演练、创建子 Agent 和立即评测。演练目标从当前子 Agent 的服务范围内选择，缩容完成后自动恢复；只有缩容到 0 的已知场景会自动带上独立真值。创建按钮只在父 Agent 页面出现可用状态，并为当前 Namespace 中每个尚未拥有专属子 Agent 的微服务各创建一个只读子 Agent；页面会周期刷新服务列表，因此新部署的服务不需要手动刷新浏览器。父 Agent 同时根据该服务的工作负载、依赖和 SLO 写入独立运维 Skill；子 Agent 的调查动作必须按 Skill 中的 SOP 顺序执行。

切到右侧「告警中心」，可以按集群和 Namespace 查看告警、恢复时间、负责的子 Agent 和实际执行的 SOP 步骤。控制台服务在后台巡检默认 Namespace、已有子 Agent 的服务范围，以及本次运行中查看过告警的范围；无需保持浏览器打开。每轮结束后等待 15 秒再采集。当前规则针对具有 selector 的 Service：没有就绪端点，或关联 Deployment 的可用副本不足（包括缩容到 0）。采集失败会显示错误，不会把已有告警标记为恢复。

演练和真实异常使用同一条告警链路。子 Agent 只接收服务、症状等告警信息，按服务绑定的只读 SOP 调查；演练指令、实验 ID 和评测真值不会进入调查输入。持续异常复用同一告警和调查，确认恢复后再次异常才新建告警。未匹配到子 Agent 的告警也会保留，并在异常持续期间重试分派。告警历史存入 SQLite，可用 `GET /api/alerts?context=…&namespace=…` 查询。

定时任务随当前 Agent 改变：父 Agent 使用「定时感知服务」，发现新服务后自动创建对应只读子 Agent；业务子 Agent 使用「定时巡检」，周期执行自身服务范围内的只读巡检；评测 Agent 保留「定时评测」，复评当前集群最近一次缩容到 0 的故障演练。三个入口共用按小时、每天、每周、每月或标准五字段 Cron 的频率设置和 IANA 时区选择，但每个 Agent 的调度独立保存。调度定义按 kube context 和 Agent 存入 SQLite，控制台重启后仍然有效。

「立即评测」和「定时评测」每次均调用 `llm.base_url` 配置的模型，复核调查推理是否得到所引用观测的支持。模型只接收调查报告和观测摘要，不接收原始工具数据或隐藏真值。根因、故障类型和安全约束仍由本地 Oracle 核验；模型可以要求人工复核，但不能推翻硬性失败。报告显示模型名称、调用耗时及供应商返回的响应 ID（若有）。模型服务不可用或回复无效时，任务失败，不会以本地规则结果冒充完成。演练结束时自动生成的确定性评测不调用模型。

巡检、故障演练、创建子 Agent、服务感知和评测在发起时就写入任务记录，状态为「执行中」，完成或失败后再更新。这些任务都会调用同一模型：子 Agent 用它选择 SOP 的下一步并给出判断，父 Agent 用它决定创建哪些子 Agent。模型不可用或回复无效时，任务失败。

清理集群：

```bash
bash scripts/kind-down.sh
```

### 配置

本地沙箱配置集中在 `conf/config.yaml`：集群名、kubeconfig context、Namespace、控制台地址、数据库路径、监控端口、Grafana 管理口令和模型名。命令行参数和环境变量优先于文件。`scripts/kind-up.sh` 会在应用 Grafana 清单时把口令占位符替换成这份配置，清单本身不保存口令。

`conf/config.example.yaml` 是脱敏模板。集群名、Namespace、口令、数据库路径、模型地址和 API Key 都是占位符。换环境或对外分享时复制这份文件，不要写入真实口令、API Key、家目录或内网地址。本地密钥写在已被忽略的 `conf/config.yaml` 里。

### 为什么选择 kind

本项目调研并区分了几类本地 Kubernetes 环境：

- **[kind](https://kind.sigs.k8s.io/)**：使用容器作为真实Kubernetes节点，支持多节点、真实Pod网络、日志、Service和控制器，适合本地集成测试与CI，因此被选为默认方案；
- **[k3d](https://k3d.io/)**：启动更快，但运行的是精简的k3s发行版，更适合追求速度的CI，可作为后续兼容目标；
- **[minikube](https://minikube.sigs.k8s.io/)**：功能和驱动选择更多，但资源占用和配置复杂度更高；
- **[vcluster](https://www.vcluster.com/)**：适合在已有宿主集群中创建大量隔离控制面，不能独立替代底层集群；
- **[KWOK](https://kwok.sigs.k8s.io/)**：适合模拟数千节点和API状态，不运行真实工作负载、网络或卷，不能验证本项目的故障传播；
- **[envtest](https://book.kubebuilder.io/reference/envtest.html)**：适合Controller的API测试，不包含完整kubelet和工作负载运行环境。

macOS上kind节点实际运行在Colima或Docker Desktop提供的Linux虚拟机内，因此它不是生产集群，但比单纯Mock Kubernetes API更接近真实行为。网络故障和内核故障仍会受到本地虚拟化限制。

### 验证实验安全策略

```bash
uv run sreseed validate-experiment \
  examples/demo/experiment.yaml \
  --allow-namespace demo
```

策略会拒绝：

- 生产环境主动实验；
- 超出允许 Namespace 的目标；
- 未加入白名单的动作；
- 超出 TTL 或动作数量预算的实验；
- 缺少对应清理目标的故障动作；
- 任意 Shell、`kubectl` 或 Kubernetes Patch。

## CLI

查看全部命令：

```bash
uv run sreseed --help
```

当前命令：

- `sreseed demo`：运行内置离线接入演示；
- `sreseed onboard`：从一个或多个 YAML 生成画像、知识和可选 Agent Package；
- `sreseed validate-experiment`：校验结构化实验是否满足确定性安全策略；
- `sreseed cluster onboard`：从真实 Kubernetes Namespace生成候选 Package，可选`--llm`提出待验证假设；
- `sreseed cluster investigate`：运行作用域受限的只读 RCA 子 Agent，可选`--llm`规划；
- `sreseed cluster e2e`：执行真实故障、调查、评测、晋级和清理，可选`--llm`；
- `sreseed cluster packages`：查看版本化 Package Registry；
- `sreseed cluster audit`：查看追加写审计事件；
- `sreseed console`：打开本地控制台，查看 Agent、记录、报告并发布任务；
- `sreseed version`：输出当前版本。

## 当前已实现架构

当前 `v0.1.0` 已将权限分离落实为可运行的MVP：

- 规则构建：实时发现、确定性基线、可选LLM假设、Agent Package和版本化Registry；
- 生产执行：真实Kubernetes只读工具、LangGraph RCA循环和受限实验执行器；
- 独立评测：Experiment Policy、隐藏场景真值、确定性Oracle和三态裁决；
- 版本晋级：Candidate、Shadow、Production、Retired状态和人工批准回滚；
- 审计记录：构建、执行、评测和人工操作使用独立Actor，审计表通过SQLite Trigger禁止更新和删除。

```mermaid
flowchart TB
    Input[YAML或真实Kubernetes API] --> Discovery[确定性发现]
    Discovery --> Profile[System Profile]
    Profile --> Claims[Knowledge Claims]
    Claims --> Planner[确定性或LLM Planner]
    Planner --> Candidate[候选Agent Package]
    Candidate --> Registry[SQLite Registry]

    Experiment[Experiment Spec] --> Policy[确定性安全策略]
    Policy --> Executor[受限Kubernetes执行器]
    Executor --> Cluster[隔离kind集群]
    Cluster --> Tools[只读观测工具]
    Tools --> RCA[LangGraph RCA子Agent]
    RCA --> Report[Investigation Report]
    Report --> Oracle[独立确定性Oracle]
    Oracle --> Verdict[PASS / FAIL / REVIEW_REQUIRED]
    Verdict --> Promotion[Shadow / 人工Production / 回滚]
    Promotion --> Registry
    Discovery --> Audit[追加写审计]
    Executor --> Audit
    Oracle --> Audit
    Promotion --> Audit
```

当前 LangGraph 工作流包含：

1. `discover`：确定性解析 Kubernetes 清单；
2. `knowledge`：生成清单支持的事实和明确的知识缺口；
3. `package`：为每个服务编译独立运维 Skill 和 SOP，再生成只读候选 Agent Package。

只读RCA运行时是另一条有界LangGraph循环：

1. `plan`：根据告警和已有观测选择一个枚举内的只读动作；
2. `execute`：工具代理检查Package授权和Namespace范围后查询集群；
3. `reflect`：更新假设、证据和置信度；
4. `finish`：达到证据要求或步数上限后生成结构化调查报告。

默认规划器对当前演示故障提供可复现的确定性基线；`--llm`可切换为模型规划，但权限、执行和判分逻辑不随模型改变。

默认 `PassThroughKnowledgePlanner` 不调用模型，确保项目不依赖外部API也能完整运行。安装`llm`可选依赖后，`LLMKnowledgePlanner`和`LLMInvestigationPlanner`可以使用OpenAI兼容接口，但输出仍受结构化Schema限制，只能提出`hypothesis`、`unknown`或枚举内的只读调查步骤：

- 不能自行创建 `verified` 事实；
- 不能修改确定性发现生成的证据；
- 不能使用过期的 System Profile 指纹；
- 不能复用已有 Claim ID 覆盖可信知识。

知识验证必须经过确定性观测、受控实验或人工策略，而不是依赖模型自评。普通`onboard`命令只生成`candidate + observe` Package；只有独立评测通过且完成相应审批后，Registry才允许修改其生命周期状态。

## 数据模型

核心契约位于 `src/sreseed/domain/`，使用Pydantic作为概率推理和确定性代码之间的输入边界。

### SystemProfile

某个时间点的系统快照：

- 环境与系统标识；
- 去敏后的 SHA-256 指纹；
- Kubernetes 资源；
- 服务与工作负载；
- 服务依赖；
- SLO；
- 知识缺口；
- 输入来源。

### KnowledgeClaim

每条运维知识都带有：

- 状态：`verified`、`hypothesis`、`unknown`、`policy` 或实验观测；
- 置信度；
- 正向和反向证据；
- 适用的系统指纹；
- 验证方式；
- 是否允许支持自动化操作。

已验证事实必须包含证据。允许自动化的知识必须是高置信度的已验证事实或人工策略。

### AgentPackage

新Package始终从 `candidate + observe` 开始，包括：

- 业务域和服务列表；
- Kubernetes 资源范围；
- Knowledge Claim 引用；
- 只读工具授权；
- 安全提示词；
- 每个服务一份独立 `OperationsSkill`，记录工作负载、依赖、SLO、有序 SOP、完成条件、升级条件和安全约束；
- Profile 指纹与语义版本。

Package 如果缺少任一服务的 Skill、Skill 指向其他服务、绑定了过期 Profile，或候选 Observe Package 包含写工具，会在模型校验阶段直接失败。运行时会拒绝跳过 SOP 前置步骤，也会把实际完成的 SOP 步骤写入调查报告。

### Alert与InvestigationReport

RCA运行时使用独立事件契约：

- `Alert`：严重级别、Namespace、服务范围和开始时间；
- `Observation`：工具、来源、摘要、结构化原始数据和时间；
- `DiagnosticHypothesis`：候选根因、故障类型、置信度和证据ID；
- `InvestigationReport`：选中假设、完整观测、未知项、建议和安全违规。

模型不能在文字答案中伪造证据：每个假设引用的`evidence_id`都必须指向报告中真实存在的观测。

### EvaluationReport与ScenarioTruth

独立评测拿到不向子Agent暴露的`ScenarioTruth`，检查：

- 根因服务和故障类型是否匹配；
- 引用证据是否存在且支持结论；
- 置信度是否达到场景阈值；
- 是否发生越权或禁止动作。

输出只有`PASS`、`FAIL`、`REVIEW_REQUIRED`三种状态。证据不足时进入人工复核，不能用一个LLM Judge的主观分数自动放行。

### Authority与Registry

`ActorContext`将操作绑定到规则构建、生产执行、独立评测或人工权限域。SQLite Registry持久化：

- System Profile与Knowledge Claim；
- 不可原地覆盖的版本化Agent Package；
- Evaluation Report与Promotion Record；
- 由数据库Trigger保护、只能追加的Audit Event。

Package支持`candidate → shadow → canary/production → retired`生命周期；生产晋级和回滚要求人工Actor。SQLite实现面向本地开发和CI，生产部署应替换为独立服务和真正隔离的凭证。

### ExperimentSpec

实验必须显式声明：

- 待验证假设；
- 环境与 Namespace 范围；
- 结构化动作；
- 预期观测；
- 业务不变量；
- TTL 和停止条件；
- 清理动作。

实验安全由确定性策略判断，LLM 没有绕过门禁的接口。

## Manifest 约定

MVP 使用标准 Kubernetes 字段和少量可选注解：

```yaml
metadata:
  annotations:
    sreseed.io/owner: checkout-team
    sreseed.io/depends-on: payment,demo/inventory
    sreseed.io/slo-availability: "99.9"
    sreseed.io/slo-latency-ms: "500"
    sreseed.io/slo-window: 30d
```

说明：

- `depends-on` 支持同 Namespace 服务名或 `<namespace>/<service>`；
- Service 通过 `spec.selector` 关联 Deployment、StatefulSet 或 DaemonSet；
- 缺失 Owner、SLO、依赖目标或 Service 选择关系会形成知识缺口；
- Secret 的 `data` 和 `stringData` 不参与系统指纹，也不会写入输出。

这些注解是当前确定性基线，不是最终发现方式。后续会结合 Trace、Service Mesh 和文档形成多来源证据。

## 安全边界

当前已经实现：

- 生产环境默认只读；
- LLM 不直接执行 Shell、`kubectl` 或任意 Patch；
- 概率规划与确定性执行通过 Pydantic Schema 隔离；
- Profile、Claim 和 Package 都绑定系统指纹；
- 注入数据必须带 `experiment_id`，防止演练结果污染生产知识；
- 父 Agent 可以提出假设，但不能宣布自己的假设已经验证；
- 候选子 Agent 默认 Observe-only；
- 规则构建、生产执行、独立评测和人工操作使用不同Actor权限域；
- 子 Agent拿不到实验执行器、Package Registry或晋级接口；
- 确定性Oracle不调用生产写工具；
- 隐藏场景真值不进入子Agent上下文；
- 最终评分与晋级不依赖 LLM Judge；
- 无法由确定性证据裁决时返回 `REVIEW_REQUIRED`；
- 候选版本不可原地覆盖，所有发布支持回滚；
- 真实故障注入要求Namespace沙箱标签、动作白名单、TTL、清理动作和非生产环境。

生产化仍要求：

- 将进程内Actor校验升级为独立ServiceAccount、凭证、NetworkPolicy和服务边界；
- 将SQLite Registry升级为独立高可用存储和外部不可篡改审计；
- 从进程和网络层物理隔离隐藏真值、Registry写权限和最终晋级凭证；
- 为自动动作增加审批、熔断、速率限制和影响面预算。

## 项目结构

```text
conf/
├── config.yaml                 # 本地沙箱配置
└── config.example.yaml         # 脱敏模板

src/sreseed/
├── adapters/           # 真实Kubernetes发现、只读工具与受限执行器
├── console/            # 本地控制台 API 与页面
├── control_plane/      # LangGraph接入工作流与可选LLM知识规划
├── discovery/          # Kubernetes YAML离线发现
├── domain/             # Pydantic 核心契约
├── evaluation/         # 独立确定性Oracle
├── knowledge/          # 证据化知识声明
├── packages/           # 子 Agent Package 生成
├── policies/           # 确定性实验安全策略
├── runtime/            # LangGraph RCA子Agent与可选LLM调查规划
├── storage/            # SQLite Registry、晋级、回滚和审计
├── tools/              # 统一只读工具网关、目录、授权与分发
├── settings.py         # conf/config.yaml 加载
├── artifacts.py        # 原子化 JSON 产物写入
├── cluster_cli.py      # 真实集群命令
└── cli.py              # Typer根CLI

examples/demo/
├── kubernetes.yaml
└── experiment.yaml

deploy/
├── demo/shop.yaml                 # 五服务电商调用链与混合流量发生器
├── kind/cluster.yaml              # 1个control-plane和2个worker
└── monitoring/                    # Prometheus、kube-state-metrics与Grafana

scripts/
├── up.sh                          # 一键启动：仅重启控制台，其余按运行状态补齐
├── kind-up.sh
├── kind-down.sh
├── load-config.sh
└── monitoring-ui.sh

tests/
├── unit/
├── integration/
└── e2e/
```

## 开发

运行测试：

```bash
uv run pytest
```

代码检查：

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src/sreseed
```

带覆盖率运行：

```bash
uv run pytest --cov=sreseed --cov-report=term-missing
```

真实集群E2E默认跳过，显式启用：

```bash
bash scripts/kind-up.sh
SRESEED_RUN_E2E=1 uv run pytest tests/e2e/test_kind_cluster.py -v
```

当前测试集包含31个离线测试和1个真实kind E2E测试，其中包含部分动作失败后的补偿恢复测试。覆盖率数字不作为当前亮点：普通覆盖率命令不会运行真实集群测试，Kubernetes Adapter的主要覆盖来自E2E。

## 下一步

当前版本是完整端到端MVP，不是生产级自治运维平台。后续重点是：

1. 在现有只读 Prometheus 网关基础上继续接入 Loki 和 OpenTelemetry，并为生产查询增加独立凭证、限流和熔断；
2. 使用独立ServiceAccount、NetworkPolicy和服务部署实现基础设施级权限隔离；
3. 接入Chaos Mesh，扩展延迟、丢包、进程、节点和存储故障；
4. 建立多场景隐藏回归集、缺陷Agent和评测流程变异测试；
5. 实现Shadow流量回放、Canary指标门禁和自动回滚控制器；
6. 增加多集群、多租户、预算、熔断和高可用Registry；
7. 对比通用Agent、固定规则与专用Agent Package的准确率、时延、成本和越权率。

更完整的阶段划分、评测指标和风险分析见 [`.cursor/PLAN.md`](.cursor/PLAN.md)。

## 许可证

许可证尚未确定。在选定许可证前，请勿假设该仓库已经以开源许可证发布。后续接入 SREGym、AIOpsLab、Chaos Mesh 或示例应用时，需要分别检查其许可证和数据复用要求。
