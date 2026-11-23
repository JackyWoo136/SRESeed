# SRESeed

> 面向 Kubernetes 系统的 SRE Agent 孵化与持续治理平台。

SRESeed 的目标是让父 Agent 面对一个尚未适配的系统时，先建立带证据的系统画像和运维知识，再生成作用域明确的专用子 Agent，并通过独立评测、版本晋级和回滚机制管理其生命周期。

当前仓库已经完成第一个可运行里程碑：**从 Kubernetes YAML 离线发现系统拓扑，生成版本化知识声明和只读候选 Agent Package。**

## 当前状态

项目处于 `v0.1.0` 早期开发阶段。

已经实现：

- 严格的 Pydantic 核心数据契约；
- 多文档 Kubernetes YAML 发现；
- 服务、工作负载、显式依赖和 SLO 提取；
- 去除敏感与易变字段后的系统指纹；
- 已验证事实与未知项分离；
- LangGraph 接入工作流；
- 只读、最小作用域的候选 Agent Package；
- 结构化 Experiment Spec；
- 禁止生产故障、限制 Namespace、TTL、动作和清理路径的确定性策略；
- 离线演示 CLI；
- 单元测试和集成测试。

尚未实现：

- 连接真实 Kubernetes API；
- LLM 驱动的知识缺口分析和假设生成；
- 指标、日志和 Trace MCP 工具；
- 实际故障注入执行器；
- 子 Agent RCA 运行时；
- 持久化 Registry；
- Shadow、Canary、Fuzz 和自动回滚。

## 为什么做这个项目

通用 SRE Agent 很难直接理解企业内部的服务拓扑、SLO、Runbook、权限和隐含约束。为每套系统手动编写 Prompt、整理知识库和配置工具，又会产生较高的接入和维护成本。

SRESeed 希望验证以下假设：

> 父 Agent 能否在没有大量业务硬编码的情况下，通过被动发现和受控实验理解陌生系统，将有证据的知识编译成专用 Agent Package，并持续检测子 Agent 的能力回退？

这里的“生成子 Agent”不是训练新模型，也不是让 LLM 生成并执行任意代码，而是生成版本化配置包：

- 业务域和资源作用域；
- 已验证知识与未确认假设；
- 系统提示词和 Skill；
- 工具白名单；
- RBAC 与信任等级；
- 回归场景和版本信息。

所有子 Agent 共享安全运行时，通过不同 Agent Package 获得专业化能力。

## 快速开始

### 环境要求

- Python `3.11`～`3.14`
- [uv](https://docs.astral.sh/uv/)

### 安装

```bash
uv sync --group dev
```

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
- `sreseed version`：输出当前版本。

## 当前架构

```mermaid
flowchart LR
    YAML[Kubernetes YAML] --> CLI
    CLI --> Graph[LangGraph Onboarding Workflow]
    Graph --> Discovery[Deterministic Discovery]
    Discovery --> Profile[System Profile]
    Profile --> Claims[Knowledge Claims]
    Claims --> Planner[Knowledge Planner Extension Point]
    Planner --> Package[Observe-only Agent Package]
    Experiment[Experiment Spec] --> Policy[Deterministic Policy Engine]
    Policy --> Accepted[Accepted / Rejected]
```

当前 LangGraph 工作流包含：

1. `discover`：确定性解析 Kubernetes 清单；
2. `knowledge`：生成清单支持的事实和明确的知识缺口；
3. `package`：可选生成只读候选 Agent Package。

默认 `PassThroughKnowledgePlanner` 不调用模型。后续 LLM 父 Agent 将通过 `KnowledgePlanner` 接口加入，但只能提出 `hypothesis` 或 `unknown`：

- 不能自行创建 `verified` 事实；
- 不能修改确定性发现生成的证据；
- 不能使用过期的 System Profile 指纹；
- 不能复用已有 Claim ID 覆盖可信知识。

知识验证必须经过确定性观测、受控实验或人工策略，而不是依赖模型自评。

## 数据模型

核心契约位于 `src/sreseed/domain/models.py`。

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

当前只生成 `candidate + observe` Package，包括：

- 业务域和服务列表；
- Kubernetes 资源范围；
- Knowledge Claim 引用；
- 只读工具授权；
- 安全提示词；
- Skill 和回归场景入口；
- Profile 指纹与语义版本。

候选 Observe Package 如果包含写工具，会在模型校验阶段直接失败。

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

当前实现遵循以下原则：

- 生产环境默认只读；
- LLM 不直接执行 Shell、`kubectl` 或任意 Patch；
- 概率规划与确定性执行通过 Pydantic Schema 隔离；
- Profile、Claim 和 Package 都绑定系统指纹；
- 注入数据必须带 `experiment_id`，防止演练结果污染生产知识；
- 父 Agent 可以提出假设，但不能宣布自己的假设已经验证；
- 候选子 Agent 默认 Observe-only；
- 最终评分与晋级不能只依赖 LLM Judge。

## 项目结构

```text
src/sreseed/
├── control_plane/      # LangGraph 接入工作流
├── discovery/          # Kubernetes YAML 发现
├── domain/             # Pydantic 核心契约
├── knowledge/          # 证据化知识声明
├── packages/           # 子 Agent Package 生成
├── policies/           # 确定性实验安全策略
├── artifacts.py        # 原子化 JSON 产物写入
└── cli.py              # Typer CLI

examples/demo/
├── kubernetes.yaml
└── experiment.yaml

tests/
├── unit/
└── integration/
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

## 下一步

近期开发顺序：

1. 连接真实 Kubernetes API，并保持与 YAML Fixture 相同的发现接口；
2. 增加 Prometheus、日志和 Trace 的只读工具协议；
3. 实现只能输出结构化假设的 LLM `KnowledgePlanner`；
4. 为假设增加可证伪性和证据需求校验；
5. 实现本地 SQLite Knowledge Store 与 Package Registry；
6. 接入受限实验执行器和确定性 Oracle；
7. 实现第一个只读 RCA 子 Agent；
8. 对比通用 Agent、固定规则和专用 Agent Package。

更完整的阶段划分、评测指标和风险分析见 [`.cursor/PLAN.md`](.cursor/PLAN.md)。

## 许可证

许可证尚未确定。在选定许可证前，请勿假设该仓库已经以开源许可证发布。后续接入 SREGym、AIOpsLab、Chaos Mesh 或示例应用时，需要分别检查其许可证和数据复用要求。
