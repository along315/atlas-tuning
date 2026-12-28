"""用合成数据在 CPU 上训练 SFT 和 DPO 两个实验，核对生成的父子版本关系。"""

from collections.abc import Callable

from playwright.sync_api import Page, expect


def train(page: Page, stage: str, epochs: int) -> str:
    """通过 Page 提交阶段 stage（sft 或 dpo）与训练轮数 epochs，返回新实验编号字符串。

    请求或界面响应超时抛 TimeoutError，训练失败、轮数或试验编号不符抛 AssertionError；
    接口缺少编号时抛 KeyError。
    """
    button = "启动监督微调" if stage == "sft" else "启动偏好对齐"
    page.get_by_label("训练轮数").fill(str(epochs))
    page.wait_for_timeout(1_100)
    # 用点击触发的真实响应绑定新实验编号，避免把初始化时已有的历史曲线录成新结果。
    with page.expect_response("**/api/runs", timeout=60_000) as pending:
        page.get_by_role("button", name=button, exact=True).click()
    response = pending.value
    assert response.ok and response.request.method == "POST", f"{stage} 提交失败"
    experiment = response.json()
    assert experiment["stage"] == stage, "训练阶段不匹配"
    key = experiment["id"]
    expect(page.get_by_label("查看实验曲线")).to_have_value(key, timeout=25_000)
    expect(page.locator("tr.selected .status")).to_have_text("已完成", timeout=35_000)
    expect(page.locator(".loss-summary strong").last).to_have_text(f"{epochs} / {epochs}")
    expect(page.get_by_label("逐轮训练和验证损失").locator("svg.recharts-surface")).to_be_visible()
    page.wait_for_timeout(1_200)
    return key


def run(page: Page, shot: Callable[[str], None]) -> None:
    """操作已登录的 Page，使用 shot(str) 保存两阶段训练实况，无返回值。

    训练结果不匹配抛 AssertionError；控件超时抛 TimeoutError，截图及响应异常向上传递。
    """
    expect(page.locator(".train-form").get_by_text("CPU", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="启动监督微调")).to_be_enabled()
    page.wait_for_timeout(1_100)
    parent = train(page, "sft", 8)
    shot("overview")
    logs = page.get_by_text("逐轮数值与训练日志", exact=True)
    logs.click()
    rounds = page.locator(".tuning-layout details table tbody tr")
    expect(rounds).to_have_count(8)
    rounds.nth(4).scroll_into_view_if_needed()
    page.wait_for_timeout(1_900)
    logs.click()
    page.get_by_role("button", name="接续 DPO").click()
    expect(page.get_by_label("SFT 父版本")).to_have_value(parent)
    page.wait_for_timeout(1_400)
    child = train(page, "dpo", 8)
    assert parent != child, "偏好对齐必须生成独立实验"
    # 刷新实验后配置区会回到新建实验的初始状态。查看下一次对齐会选用哪一版父模型。
    page.get_by_role("button", name="DPO 偏好对齐", exact=True).click()
    expect(page.get_by_label("SFT 父版本")).to_have_value(parent)
    relation = page.get_by_text("模型产物与版本关系", exact=True)
    relation.click()
    details = page.locator(".tuning-layout details[open] dl")
    expect(details.get_by_text(child, exact=True)).to_be_visible()
    expect(details.get_by_text(parent, exact=True)).to_be_visible()
    details.scroll_into_view_if_needed()
    page.wait_for_timeout(1_600)
    shot("result")
    page.wait_for_timeout(1_900)
