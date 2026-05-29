"""
Dify Chatflow 工作流逻辑验证与模拟测试脚本
测试「第一性原理·万能方案参谋」的完整工作流逻辑

用法:
  python workflow_simulation_test.py
  python workflow_simulation_test.py --interactive  # 交互式模式
"""
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8')

# ============================================================
# 模拟配置：模型选择
# ============================================================
MODEL_CONFIG = {
    "boundary_explorer": {
        "name": "Qwen-VL-Max (或 GLM-4V-Plus)",
        "temperature": 0.1,
        "vision": True,
        "memory": True
    },
    "system_architect": {
        "name": "Qwen-VL-Max (或 GLM-4V-Plus)",
        "temperature": 0.6,
        "vision": True,
        "memory": True
    },
    "red_team_critic": {
        "name": "DeepSeek-V3",
        "temperature": 0.1,
        "vision": False,
        "memory": True
    },
    "final_decision": {
        "name": "DeepSeek-V4",
        "temperature": 0.2,
        "vision": False,
        "memory": True
    }
}

# ============================================================
# 模拟节点逻辑
# ============================================================

def simulate_boundary_explorer(user_input: str, has_files: bool = False):
    """
    模拟「自适应边界探索官」节点的行为逻辑。

    在真实运行中，这个节点会：
    1. 识别任务本质
    2. 推演必决边界条件
    3. 检查信息是否充分
    4. 输出 [STATUS: NEED_INFO] 或 [STATUS: READY]
    """
    print("=" * 70)
    print("🔍 [节点 1] 自适应边界探索官 — 模拟分析")
    print(f"   模型: {MODEL_CONFIG['boundary_explorer']['name']}")
    print(f"   温度: {MODEL_CONFIG['boundary_explorer']['temperature']}")
    print(f"   视觉: {'开启' if MODEL_CONFIG['boundary_explorer']['vision'] else '关闭'}")
    print(f"   记忆: {'开启' if MODEL_CONFIG['boundary_explorer']['memory'] else '关闭'}")
    print()
    print(f"   📥 用户输入: {user_input[:150]}...")
    print(f"   📎 附件: {'是' if has_files else '否'}")
    print()

    # 模拟第一性原理分析
    # 检查是否包含关键约束信息
    has_time_budget = any(kw in user_input for kw in ['时间', '每周', '每天', '小时', '全职', '兼职', 'deadline', '周期'])
    has_resources = any(kw in user_input for kw in ['预算', '费用', '资源', '工具', '设备', '免费'])
    has_goal = any(kw in user_input for kw in ['目标', '想做', '想要', '转向', '转型', '学习', '规划', '开发'])

    # 动态推演：根据问题类型确定条件
    deficits = []
    if not has_time_budget:
        deficits.append("时间预算/精力投入（例如：每周可投入多少小时？是兼职还是全职做？）")
    if not has_resources:
        deficits.append("可用资源与限制（例如：预算范围？已有工具/设备？可调用的外部资源？）")
    if not has_goal:
        deficits.append("具体目标与现状（例如：当前的起点是什么？期望达到的具体结果是什么？）")

    if deficits:
        status = "NEED_INFO"
        print("   📋 分析结果: [STATUS: NEED_INFO]")
        print("   📋 任务本质诊断: 该诉求缺乏落地所需的物理边界约束")
        print("   📋 必决边界条件:")
        for i, d in enumerate(deficits, 1):
            print(f"      {i}. {d}")
        print()

        return {
            "status": "NEED_INFO",
            "route": "ELSE",
            "questions": deficits,
            "next_node": "answer_ask (追问回复)"
        }
    else:
        status = "READY"
        print("   ✅ 分析结果: [STATUS: READY]")
        print("   ✅ 任务本质诊断: 用户已提供充分的物理边界约束")
        print("   ✅ 系统边界已锁定，进入方案生成阶段")
        print()

        return {
            "status": "READY",
            "route": "IF",
            "next_node": "system_architect (第一性原理架构师)"
        }


def simulate_system_architect(user_input: str, has_files: bool = False):
    """模拟「第一性原理架构师」节点的行为"""
    print("=" * 70)
    print("🏗️  [节点 2] 第一性原理架构师 — 模拟分析")
    print(f"   模型: {MODEL_CONFIG['system_architect']['name']}")
    print(f"   温度: {MODEL_CONFIG['system_architect']['temperature']}")
    print(f"   视觉: {'开启' if MODEL_CONFIG['system_architect']['vision'] else '关闭'}")
    print()

    # 模拟两阶段分析
    print("   📊 第一阶段：系统态拆解 (State A → State B)")
    print("   ────────────────────────────────────────")

    # State A: 从输入提取（模拟简略）
    print("   📌 现状系统态 (State A):")
    print("      - 已从用户输入和附件中提取当前资产/状况")
    print("   📌 目标系统态 (State B):")
    print("      - 已从用户输入中提炼终局交付标准")
    print()
    print("   📊 第二阶段：降维重构指南")
    print("   ────────────────────────────────────────")
    print("   📌 核心摩擦力识别:")
    print("      - 已分析从 State A 到 State B 的最大阻力")
    print("   📌 破局行动流 (Workflow):")
    print("      - 已拆解为指向消灭核心摩擦力的具体动作")
    print("   📌 容错架构:")
    print("      - 已在不确定环节标注 [风险/不确定项]")
    print("      - 已给出 Plan B 平替路径")
    print()

    return {"status": "completed", "next_node": "red_team_critic (红队压力测试刺客)"}


def simulate_red_team():
    """模拟「红队压力测试刺客」节点的行为"""
    print("=" * 70)
    print("🗡️  [节点 3] 红队压力测试刺客 — 模拟审查")
    print(f"   模型: {MODEL_CONFIG['red_team_critic']['name']}")
    print(f"   温度: {MODEL_CONFIG['red_team_critic']['temperature']}")
    print(f"   视觉: {'开启' if MODEL_CONFIG['red_team_critic']['vision'] else '关闭'}")
    print()

    # 模拟审查维度
    print("   🔍 审查维度 1: 单点故障风险 (SPOF)")
    print("      → 检查方案中是否存在一旦失效就全盘崩溃的环节")
    print("   🔍 审查维度 2: 资源错配与意淫")
    print("      → 检查是否假设用户具备不存在的超能力或资源")
    print("   🔍 审查维度 3: 逻辑跃迁")
    print("      → 检查从现状到目标的推演是否存在逻辑断层")
    print()
    print("   📋 输出: 🚨 红队压力测试报告")
    print("      - 脆弱性漏洞列表")
    print("      - 系统性错配清单")
    print("      - 降维修补建议")
    print()

    return {"status": "completed", "next_node": "final_decision (终审决断综合体)"}


def simulate_final_decision():
    """模拟「终审决断综合体」节点的行为"""
    print("=" * 70)
    print("🏆 [节点 4] 终审决断综合体 — 模拟输出")
    print(f"   模型: {MODEL_CONFIG['final_decision']['name']}")
    print(f"   温度: {MODEL_CONFIG['final_decision']['temperature']}")
    print(f"   视觉: {'开启' if MODEL_CONFIG['final_decision']['vision'] else '关闭'}")
    print()

    # 模拟最终交付结构
    print("   📦 最终交付物结构:")
    print()
    print("   一、 核心破局引擎与摩擦力规避")
    print("      - 点明最具杠杆率的底层核心解")
    print("      - 标示已规避的红队重点雷区")
    print()
    print("   二、 资产沉淀与长期复利")
    print("      - 列出本方案执行后的可复用资产")
    print("      - 指明长期复利杠杆点")
    print()
    print("   三、 动态依赖链条")
    print("      - 提供前后置依赖关系的执行链路")
    print("      - 时序/流程说明")
    print()
    print("   四、 最小化可行测试 (MVP)")
    print("      - 24 小时内第一个最小验证动作")
    print()

    return {"status": "completed", "next_node": "answer_final (方案直出)"}


# ============================================================
# 测试用例
# ============================================================

TEST_CASES = [
    {
        "name": "测试 1: 信息严重不足",
        "input": "帮我写一个AI软件的开发方案",
        "has_files": False,
        "expected_route": "ELSE"
    },
    {
        "name": "测试 2: 信息接近完整（包含时间预算和目标）",
        "input": "我在广州，全职找工作，想从传统硬件售前转向AI软件售前方向。每天能投入8小时学习准备。这是我的简历和岗位市场数据，帮我制定转型方案。",
        "has_files": True,
        "expected_route": "IF"
    },
    {
        "name": "测试 3: 学习方案（无时间约束）",
        "input": "我想学Python做数据分析",
        "has_files": False,
        "expected_route": "ELSE"
    },
    {
        "name": "测试 4: 简历优化（无目标方向）",
        "input": "帮我优化我的简历",
        "has_files": True,
        "expected_route": "ELSE"
    },
    {
        "name": "测试 5: 完整的生活规划方案",
        "input": "我在广州，预算每月2000元，每周可投入10小时，想设计一个为期3个月的健身+学习英语的个人提升计划，目标是三个月内雅思达到6.5分，体脂率降低5%。",
        "has_files": False,
        "expected_route": "IF"
    },
]


def run_all_tests():
    """运行所有测试用例"""
    print()
    print("╔══════════════════════════════════════════════════════════════════╗")
    print("║  「第一性原理·万能方案参谋」工作流逻辑验证                         ║")
    print("║  Dify Chatflow DSL: first_principles_advisor.yml                 ║")
    print("╚══════════════════════════════════════════════════════════════════╝")
    print()

    results = []
    for i, tc in enumerate(TEST_CASES, 1):
        print(f"\n{'#' * 70}")
        print(f"# {tc['name']}")
        print(f"# 预期路由: {tc['expected_route']}")
        print(f"{'#' * 70}")
        print()

        result = simulate_boundary_explorer(tc["input"], tc.get("has_files", False))

        if result["route"] == "IF":
            simulate_system_architect(tc["input"], tc.get("has_files", False))
            simulate_red_team()
            simulate_final_decision()
            print("   🟢 最终输出 → Answer 节点 (answer_final)")
        else:
            print("   🟡 输出追问 → Answer 节点 (answer_ask)")
            print("   🟡 等待用户补充信息后，下一轮对话将继续分析")

        passed = result["route"] == tc["expected_route"]
        results.append({
            "test": tc["name"],
            "expected": tc["expected_route"],
            "actual": result["route"],
            "passed": passed
        })
        print()
        print(f"   {'✅ 通过' if passed else '❌ 失败'}: 预期 {tc['expected_route']} → 实际 {result['route']}")

    # 汇总
    print()
    print("=" * 70)
    print("测试汇总")
    print("=" * 70)
    passed_count = sum(1 for r in results if r["passed"])
    for r in results:
        status = "✅" if r["passed"] else "❌"
        print(f"  {status} {r['test']}: {r['expected']} → {r['actual']}")
    print(f"\n  通过: {passed_count}/{len(results)}")
    print()


def interactive_menu():
    """交互式模式"""
    print()
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  「第一性原理·万能方案参谋」交互式测试                   ║")
    print("╚══════════════════════════════════════════════════════════╝")
    print()
    print("这个工具会模拟 Dify Chatflow 中每个节点的行为。")
    print("输入你的诉求，观察系统如何分析、拦截或生成方案。")
    print("输入 'quit' 退出。")
    print()

    while True:
        user_input = input("> 请输入你的诉求: ").strip()
        if user_input.lower() in ('quit', 'exit', 'q'):
            break
        if not user_input:
            continue

        has_files = input("> 有附件吗？(y/n): ").strip().lower() == 'y'

        result = simulate_boundary_explorer(user_input, has_files)
        if result["route"] == "IF":
            simulate_system_architect(user_input, has_files)
            simulate_red_team()
            simulate_final_decision()
        print()


def print_summary():
    """打印方案摘要"""
    print("""
╔══════════════════════════════════════════════════════════════════╗
║                    完整交付物清单                                 ║
╠══════════════════════════════════════════════════════════════════╣
║                                                                  ║
║  📄 first_principles_advisor.yml                                 ║
║     → 直接导入 Dify 的 Chatflow DSL 文件                         ║
║     → 8 个节点，7 条连线，含条件分支                              ║
║     → 4 个 LLM 节点 + 2 个 Answer 节点                           ║
║                                                                  ║
║  📄 Dify配置指南.md                                                ║
║     → 详细的导入步骤和模型配置说明                                 ║
║     → 推荐模型供应商配置表                                        ║
║     → 测试用例                                                    ║
║                                                                  ║
║  📄 workflow_simulation_test.py (本文件)                          ║
║     → 5 个测试用例覆盖不同场景                                     ║
║     → 交互式模拟模式                                              ║
║                                                                  ║
╠══════════════════════════════════════════════════════════════════╣
║  工作流逻辑:                                                      ║
║                                                                  ║
║  start → boundary_explorer(边界探索) → condition_branch(分支)    ║
║    ├─ false → answer_ask(追问用户) → 等待补充                    ║
║    └─ true  → architect(架构) → red_team(挑刺) → judge(终审)     ║
║                  → answer_final(输出方案)                        ║
║                                                                  ║
║  关键特性:                                                        ║
║  ✓ 通用自适应 — 不预设任何行业领域                                ║
║  ✓ 第一性原理 — AI 动态推演边界条件                              ║
║  ✓ 信息不足即拦截 — 绝不自行脑补                                  ║
║  ✓ 多模态 — 支持图片/文档/表格                                   ║
║  ✓ 记忆 — 对话上下文连贯                                        ║
║  ✓ 对抗验证 — 红队压力测试后终审出稿                              ║
╚══════════════════════════════════════════════════════════════════╝
""")


if __name__ == "__main__":
    if "--interactive" in sys.argv or "-i" in sys.argv:
        interactive_menu()
    elif "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
    else:
        run_all_tests()
        print_summary()
