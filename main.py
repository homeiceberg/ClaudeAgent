import asyncio
import json
import subprocess
from datetime import datetime
from claude_agent_sdk import query, ClaudeAgentOptions, HookMatcher

# 审计日志：记录每个 agent 的每一步操作
audit_log = []

# 这是一行注释。。。。

async def audit_hook(input_data, tool_use_id, context):
    audit_log.append({
        "time": datetime.now().isoformat(),
        "tool": input_data.get("tool_name"),
        "input": input_data.get("tool_input", {}),
    })
    return {}

# 通用 hook 配置：所有 agent 共享审计能力
audit_hooks = {
    "PostToolUse": [HookMatcher(matcher=".*", hooks=[audit_hook])]
}

def get_pr_diff(repo_path: str = ".", base_branch: str | None = None) -> str:
    """获取 PR diff，自动检测默认分支，带容错处理"""
    # 自动检测默认分支名
    if base_branch is None:
        result = subprocess.run(
            ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
            cwd=repo_path, capture_output=True, text=True,
        )
        if result.returncode == 0:
            # 输出格式: refs/remotes/origin/main → 取最后一段
            base_branch = result.stdout.strip().split("/")[-1]
        else:
            # 尝试 master，其次 main
            for candidate in ["master", "main"]:
                check = subprocess.run(
                    ["git", "rev-parse", candidate],
                    cwd=repo_path, capture_output=True, text=True,
                )
                if check.returncode == 0:
                    base_branch = candidate
                    break
            else:
                raise RuntimeError("无法检测默认分支，请手动指定 base_branch 参数")

    result = subprocess.run(
        ["git", "diff", f"{base_branch}...HEAD"],
        cwd=repo_path, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff 失败: {result.stderr.strip()}")
    if not result.stdout.strip():
        print("⚠️ 警告：diff 为空（HEAD 与目标分支无差异，或仓库无提交记录）")
    return result.stdout


async def run_code_review(pr_diff: str) -> str:
    """只读 agent，审查代码质量，输出结构化报告"""
    result_text = ""
    async for message in query(
        prompt=f"""审查以下 PR diff，从这几个维度分析：
1. 代码规范：命名、格式、注释
2. 逻辑问题：边界条件、空指针、竞态
3. 性能隐患：N+1 查询、内存泄漏、不必要的循环
4. 可维护性：函数过长、职责不清、魔法数字

PR Diff:
{pr_diff}

输出 JSON 格式：{{"issues": [{{"severity": "high/medium/low", "file": "...", "line": ..., "description": "..."}}], "summary": "..."}}""",
        options=ClaudeAgentOptions(
            allowed_tools=["Read", "Glob", "Grep"],
            permission_mode="bypassPermissions",
            hooks=audit_hooks,
            max_turns=10,
        ),
    ):
        if hasattr(message, "result"):
            result_text = message.result
    return result_text

async def run_security_scan() -> str:
    """只读 agent，专注安全漏洞扫描"""
    result_text = ""
    async for message in query(
        prompt="""扫描项目代码中的安全漏洞：
1. SQL 注入、XSS、CSRF
2. 硬编码的密钥或凭证
3. 不安全的依赖版本
4. 权限校验缺失

输出 JSON：{{"vulnerabilities": [{{"severity": "critical/high/medium", "type": "...", "file": "...", "description": "...", "fix_suggestion": "..."}}]}}""",
        options=ClaudeAgentOptions(
            allowed_tools=["Read", "Glob", "Grep", "Bash"],
            permission_mode="bypassPermissions",
            hooks=audit_hooks,
            max_turns=15,
        ),
    ):
        if hasattr(message, "result"):
            result_text = message.result
    return result_text

async def run_auto_fix(review_result: str, security_result: str) -> str:
    """可写 agent，根据审查和扫描结果自动修复代码"""
    result_text = ""
    async for message in query(
        prompt=f"""根据以下审查结果修复代码：

代码审查报告：
{review_result}

安全扫描报告：
{security_result}

修复规则：
1. 只修复 severity 为 high 或 critical 的问题
2. 每次修改后运行相关测试确认没有破坏现有功能
3. 不要重构无关代码，只做最小修复
4. 修复完成后输出修改文件列表""",
        options=ClaudeAgentOptions(
            allowed_tools=["Read", "Edit", "Bash", "Glob", "Grep"],
            permission_mode="acceptEdits",
            hooks=audit_hooks,
            max_turns=30,
        ),
    ):
        if hasattr(message, "result"):
            result_text = message.result
    return result_text

async def run_test_and_report(fix_result: str) -> str:
    """运行测试，生成最终报告"""
    result_text = ""
    async for message in query(
        prompt=f"""执行以下操作：
1. 运行完整测试套件（npm test 或 pytest）
2. 统计测试通过率
3. 生成 Markdown 格式的质量报告到 pr-report.md，包含：
   - 代码审查发现的问题数量和严重程度分布
   - 安全漏洞数量
   - 自动修复的内容：{fix_result}
   - 测试通过率
   - 最终结论：是否建议合并""",
        options=ClaudeAgentOptions(
            allowed_tools=["Read", "Bash", "Write", "Glob"],
            hooks=audit_hooks,
            max_turns=15,
        ),
    ):
        if hasattr(message, "result"):
            result_text = message.result
    return result_text

async def run_pipeline():
    """完整的 PR 质量守护流水线"""
    print("🔍 阶段 1/4：代码审查...")
    pr_diff = get_pr_diff()
    review_result = await run_code_review(pr_diff)

    print("🛡️ 阶段 2/4：安全扫描...")
    security_result = await run_security_scan()

    print("🔧 阶段 3/4：自动修复...")
    fix_result = await run_auto_fix(review_result, security_result)

    print("✅ 阶段 4/4：测试验证 + 生成报告...")
    report = await run_test_and_report(fix_result)

    # 保存审计日志
    with open("audit-log.json", "w") as f:
        json.dump(audit_log, f, indent=2, ensure_ascii=False)

    print(f"流水线完成，审计日志已保存（共 {len(audit_log)} 条操作记录）")
    return report

asyncio.run(run_pipeline())