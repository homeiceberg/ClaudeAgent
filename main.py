import argparse
import asyncio
import json
import logging
import subprocess
import sys
from datetime import datetime
from typing import Optional

from claude_agent_sdk import query, ClaudeAgentOptions, HookMatcher

# 审计日志：记录每个 agent 的每一步操作
audit_log = []

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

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

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description="PR 质量守护流水线 — 代码审查、安全扫描、自动修复、测试报告",
    )
    parser.add_argument(
        "--repo-path", default=".",
        help="Git 仓库路径（默认: 当前目录）",
    )
    parser.add_argument(
        "--base-branch",
        help="对比的基准分支（默认: 自动检测远程默认分支）",
    )
    parser.add_argument(
        "--skip-security", action="store_true",
        help="跳过安全扫描阶段",
    )
    parser.add_argument(
        "--skip-fix", action="store_true",
        help="跳过自动修复阶段",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="输出详细日志",
    )
    return parser.parse_args(argv)


def get_pr_diff(repo_path: str = ".", base_branch: str | None = None) -> str:
    """获取 PR diff，自动检测默认分支，带容错处理"""
    if base_branch is None:
        # 方案1：通过远程跟踪分支列表检测（离线，最可靠）
        result = subprocess.run(
            ["git", "branch", "-r"],
            cwd=repo_path, capture_output=True, text=True,
        )
        remote_branches = result.stdout.strip()
        if result.returncode == 0 and remote_branches:
            for candidate in ["main", "master"]:
                if f"origin/{candidate}" in remote_branches:
                    base_branch = f"origin/{candidate}"
                    break
            else:
                # 远程分支都不在候选列表，取第一个 origin/ 分支
                first = [b.strip() for b in remote_branches.splitlines() if b.strip().startswith("origin/")]
                if first:
                    base_branch = first[0]
        # 方案2：如果方案1无结果，尝试本地分支
        if base_branch is None:
            for candidate in ["master", "main"]:
                check = subprocess.run(
                    ["git", "rev-parse", candidate],
                    cwd=repo_path, capture_output=True, text=True,
                )
                if check.returncode == 0:
                    base_branch = candidate
                    break
            else:
                raise RuntimeError(
                    "无法检测默认分支，请手动指定 base_branch 参数\n"
                    "用法: get_pr_diff(repo_path='.', base_branch='origin/main')"
                )

    # 使用三点语法对比：HEAD 自 base_branch 分叉以来的所有改动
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

async def run_pipeline(
    repo_path: str = ".",
    base_branch: str | None = None,
    skip_security: bool = False,
    skip_fix: bool = False,
) -> str:
    """完整的 PR 质量守护流水线"""
    print("🔍 阶段 1/4：代码审查...")
    pr_diff = get_pr_diff(repo_path=repo_path, base_branch=base_branch)
    review_result = await run_code_review(pr_diff)

    security_result = "跳过"
    if not skip_security:
        print("🛡️ 阶段 2/4：安全扫描...")
        security_result = await run_security_scan()
    else:
        print("🛡️ 阶段 2/4：安全扫描（已跳过）")

    fix_result = "跳过"
    if not skip_fix:
        print("🔧 阶段 3/4：自动修复...")
        fix_result = await run_auto_fix(review_result, security_result)
    else:
        print("🔧 阶段 3/4：自动修复（已跳过）")

    print("✅ 阶段 4/4：测试验证 + 生成报告...")
    report = await run_test_and_report(fix_result)

    # 保存审计日志
    with open("audit-log.json", "w") as f:
        json.dump(audit_log, f, indent=2, ensure_ascii=False)

    print(f"流水线完成，审计日志已保存（共 {len(audit_log)} 条操作记录）")
    return report


def main(argv: Optional[list[str]] = None) -> None:
    """入口函数：解析参数并运行流水线"""
    args = parse_args(argv)

    if args.verbose:
        logger.setLevel(logging.DEBUG)
        logger.debug("CLI 参数: %s", args)

    logger.info("启动 PR 质量守护流水线")
    logger.info("仓库路径: %s", args.repo_path)
    logger.info("基准分支: %s", args.base_branch or "自动检测")

    try:
        report = asyncio.run(run_pipeline(
            repo_path=args.repo_path,
            base_branch=args.base_branch,
            skip_security=args.skip_security,
            skip_fix=args.skip_fix,
        ))
        print(f"\n{'='*50}")
        print(report)
    except RuntimeError as e:
        logger.error("流水线异常: %s", e)
        sys.exit(1)
    except KeyboardInterrupt:
        logger.warning("用户中断流水线")
        sys.exit(130)


if __name__ == "__main__":
    main()
