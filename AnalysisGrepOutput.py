import argparse
import os
import re
import sys
from typing import Optional

from dashscope import Generation
import dashscope
from openai import OpenAI

DEFAULT_FALLBACK_MODELS = [
    'qwen3.7-plus',
    'qwen-plus',
    'deepseek-v4-pro',
]


def _is_model_unavailable_error(exc):
    """判断异常是否属于"模型不可用"类错误，适合触发 fallback 重试。"""
    msg = str(exc).lower()
    # openai.BadRequestError / 404 / dashscope SDK 常见错误文本
    indicators = [
        'model_not_found',
        'model does not exist',
        'do not have access',
        'the model',
        'invalid_request_error',
        'http 404',
        'http status code: 404',
        'status_code: 404',
        'status_code: 400',
        'not find model',
        'invalid model',
        'unknown model',
        '不存在或',
        '不存在',
    ]
    has_indicator = any(i in msg for i in indicators)
    # 额外检查是否包含数字 404/400（模型不存在/请求错误）而不是 429（限流）或 5xx（服务端）
    has_status_4xx = re.search(r'\b(404|400|401|403)\b', msg) is not None
    return has_indicator or has_status_4xx


def _dispatch_model_call(prompt, model, system_message):
    """根据模型名选择调用路径。"""
    if model == 'qwen-plus':
        return call_qwen_plus(prompt, model)
    if model.startswith('deepseek'):
        return call_model_via_openai(prompt, model, system_message)
    if model.startswith('qwen3.') or model.startswith('qwen3-'):
        return call_model_via_openai(prompt, model, system_message)
    return call_model_via_openai(prompt, model, system_message)

def parse_news_file(filename):
    """解析新闻文件，提取所有新闻信息"""
    with open(filename, 'r', encoding='utf-8') as f:
        content = f.read()

    # 去除多余的空行（连续多个空行替换为单个空行）
    content = re.sub(r'\n\s*\n+', '\n\n', content)

    # 使用正则表达式分割每条新闻
    news_pattern = r'===== 新闻 (\d+) ====='
    news_sections = re.split(news_pattern, content)

    news_list = []
    for i in range(1, len(news_sections), 2):
        if i+1 < len(news_sections):
            news_num = news_sections[i]
            news_content = news_sections[i+1]

            # 提取标题
            title_match = re.search(r'标题: (.+)', news_content)
            title = title_match.group(1).strip() if title_match else "未知标题"

            # 提取时间
            time_match = re.search(r'时间: (.+)', news_content)
            news_time = time_match.group(1).strip() if time_match else "未知时间"

            # 提取链接
            link_match = re.search(r'链接: (.+)', news_content)
            link = link_match.group(1).strip() if link_match else ""

            # 提取内容
            content_match = re.search(r'内容:\n(.+)', news_content, re.DOTALL)
            news_text = content_match.group(1).strip() if content_match else ""

            news_list.append({
                'title': title,
                'time': news_time,
                'link': link,
                'content': news_text
            })

    return news_list

def load_prompt_template(prompt_file):
    """从文件加载提示词模板"""
    with open(prompt_file, 'r', encoding='utf-8') as f:
        return f.read()

def load_old_report(old_report_file):
    """加载上一周的报告文件内容"""
    if not old_report_file:
        return None
    if not os.path.exists(old_report_file):
        print(f"警告: 上一周报告文件 '{old_report_file}' 不存在，将忽略该参数")
        return None
    with open(old_report_file, 'r', encoding='utf-8') as f:
        return f.read()

def create_analysis_prompt(news_list, custom_requirement=None, prompt_template=None, old_report_content=None, prompt_file=None):
    """创建分析提示词"""
    selected_news = news_list

    news_summary = ""
    for i, news in enumerate(selected_news, 1):
        news_summary += f"\n新闻 {i}:\n"
        news_summary += f"标题: {news['title']}\n"
        news_summary += f"链接: {news['link']}\n"
        news_summary += f"内容摘要: {news['content'][:1500]}...\n"

    if prompt_template:
        prompt = prompt_template.replace('{news_count}', str(len(selected_news)))
        prompt = prompt.replace('{news_summary}', news_summary)

        prompt_basename = os.path.basename(prompt_file) if prompt_file else ""
        if prompt_basename == "weekly_news_summery.md" and old_report_content:
            prompt = prompt.replace('{old_report}', old_report_content)
        else:
            prompt = prompt.replace('{old_report}', '')
    else:
        prompt = f"""你是一位专业的行业分析师，请对以下{len(selected_news)}篇科技新闻围绕智能驾驶进行深入分析。

{news_summary}

请按照以下要求围绕智能驾驶生成一份结构化的Markdown格式分析报告：
1. **整体概述**
   - 总结整体趋势
2. **关键看点**
   - 提取3-5个关键看点
3. **总结与建议**
   - 提供行业建议"""

    if custom_requirement:
        prompt = f"用户定制要求：{custom_requirement}\n\n{prompt}"

    return prompt

def call_qwen_plus(prompt, model='qwen-plus'):
    """调用阿里云大模型（使用原生SDK）"""
    # 从环境变量获取API密钥
    api_key = os.environ.get('DASHSCOPE_API_KEY')
    if not api_key:
        raise ValueError("请设置环境变量 DASHSCOPE_API_KEY")

    dashscope.api_key = api_key

    response = Generation.call(
        model=model,
        prompt=prompt,
        max_tokens=32000,
        temperature=0.7,
    )

    if response.status_code == 200:
        return response.output.text
    else:
        raise Exception(f"API调用失败: {response.message}")

def call_model_via_openai(prompt, model, system_message):
    """通过OpenAI兼容接口调用模型（支持deepseek-v4-pro、qwen3.7-plus等）"""
    # 从环境变量获取API密钥
    api_key = os.environ.get('DASHSCOPE_API_KEY')
    if not api_key:
        raise ValueError("请设置环境变量 DASHSCOPE_API_KEY")

    # 初始化客户端
    client = OpenAI(
        api_key=api_key,
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1"
    )

    # 发起对话请求
    completion = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_message},
            {"role": "user", "content": prompt}
        ],
        stream=False
    )

    # 返回模型的回复内容
    return completion.choices[0].message.content

def call_deepseek_v4_pro(prompt, model='deepseek-v4-pro'):
    """调用阿里云百炼的deepseek-v4-pro模型"""
    return call_model_via_openai(prompt, model, "你是一位专业的行业分析师。")

def call_qwen3_6_plus(prompt, model='qwen3.6-plus'):
    """调用阿里云百炼的qwen3.7-plus模型"""
    return call_model_via_openai(prompt, model, "你是一位专业的行业分析师。")

def save_markdown_report(content, output_file):
    """保存Markdown格式报告"""
    # 添加CSS样式
    css_style = """<style>
table {
    border-collapse: collapse;
    width: 100%;
    margin: 20px 0;
    font-size: 14px;
}
th, td {
    border: 1px solid #ddd;
    padding: 12px;
    text-align: left;
}
th {
    background-color: #f5f5f5;
    font-weight: bold;
}
tr:nth-child(even) {
    background-color: #f9f9f9;
}
tr:hover {
    background-color: #f0f0f0;
}
</style>
"""

    # AI生成声明
    ai_notice = """# ⚠️ 声明

**本报告由AI生成，仅供参考。**

---

"""

    ai_tail = """

---
以上报告由 <a href="https://github.com/wangyaosuper/WebGrep" style="color:#1a73e8; text-decoration: none;">WebGrep.ai</a> 自动生成

"""

    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(css_style)
        f.write(ai_notice)
        f.write(content)
        f.write(ai_tail)

def main():
    parser = argparse.ArgumentParser(
        description='分析新闻文件并生成智能驾驶行业分析报告',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''示例用法:
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md --model qwen-plus
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md --model deepseek-v4-pro
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md --model qwen3.7-plus
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md --custom-requirement "特别关注华为和小鹏的动态"
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md --model deepseek-v4-pro --custom-requirement "重点关注激光雷达技术发展"
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md --model qwen3.7-plus --custom-requirement "重点关注激光雷达技术发展"
  python AnalysisGrepOutput.py news.txt --prompt-file prompts/weekly_news_summery.md --old-report last_week_report.md
        '''
    )
    parser.add_argument('input_file', help='要分析的新闻文件路径')
    parser.add_argument('--prompt-file', '-p',
                       help='指定提示词模板文件路径（必填）',
                       required=True)
    parser.add_argument('--model', '-m',
                       help='指定使用的模型名称（默认: qwen-plus，可选: deepseek-v4-pro, 7-plus）',
                       default='qwen-plus')
    parser.add_argument('--custom-requirement', '-c',
                       help='添加用户定制化要求，用于补充大模型的提示词',
                       default=None)
    parser.add_argument('--old-report',
                       help='指定上一周的报告文件路径（markdown格式，仅配合 weekly_news_summery.md 使用）',
                       default=None)

    if len(sys.argv) == 1:
        parser.print_help()
        return

    args = parser.parse_args()
    run_analysis(
        input_file=args.input_file,
        prompt_file=args.prompt_file,
        model=args.model,
        custom_requirement=args.custom_requirement,
        old_report=args.old_report,
    )


def run_analysis(input_file, prompt_file, model='qwen-plus', custom_requirement=None, old_report=None) -> dict:
    """把 main() 中除了 argparse 的核心逻辑抽离到 run_analysis。

    返回 {"output_file": str, "model_used": str, "success": bool, "error": str|None}。
    保证既有 DEFAULT_FALLBACK_MODELS 链不被改动。"""
    result = {"output_file": None, "model_used": None, "success": False, "error": None}

    if not os.path.exists(input_file):
        msg = f"错误: 文件 '{input_file}' 不存在"
        print(msg)
        result["error"] = msg
        return result

    print(f"正在解析文件 '{input_file}'...")
    news_list = parse_news_file(input_file)
    print(f"找到 {len(news_list)} 条新闻")

    if not news_list:
        msg = "未找到任何新闻"
        print(msg)
        result["error"] = msg
        return result

    if not os.path.exists(prompt_file):
        msg = f"错误: 提示词文件 '{prompt_file}' 不存在"
        print(msg)
        result["error"] = msg
        return result
    print(f"正在加载提示词模板 '{prompt_file}'...")
    try:
        prompt_template = load_prompt_template(prompt_file)
        print("提示词模板加载成功")
    except Exception as e:
        msg = f"错误: 加载提示词模板失败: {str(e)}"
        print(msg)
        result["error"] = msg
        return result

    old_report_content = None
    if old_report:
        print(f"正在加载上一周报告 '{old_report}'...")
        old_report_content = load_old_report(old_report)
        if old_report_content:
            print("上一周报告加载成功")

    print("正在创建分析提示词...")
    if custom_requirement:
        print(f"用户定制要求: {custom_requirement}")
    prompt = create_analysis_prompt(news_list, custom_requirement, prompt_template, old_report_content, prompt_file)

    primary_model = model
    fallback_models = []
    for m in DEFAULT_FALLBACK_MODELS:
        if m.lower() != primary_model.lower():
            fallback_models.append(m)
    try_models = [primary_model] + fallback_models
    system_message = "你是一位专业的行业分析师。"

    analysis = None
    last_exc = None
    used_model = None
    for idx, try_model in enumerate(try_models, 1):
        label = "用户指定模型" if idx == 1 else f"回退模型 #{idx - 1}"
        print(f"[{label}] 正在调用大模型 '{try_model}' 进行分析...")
        try:
            analysis = _dispatch_model_call(prompt, try_model, system_message)
            used_model = try_model
            break
        except Exception as e:
            last_exc = e
            err_msg = str(e)
            if _is_model_unavailable_error(e):
                print(f"⚠️  模型 '{try_model}' 不可用（{err_msg[:160]}）")
                if idx == len(try_models):
                    print(f"❌ 已尝试所有回退模型，仍失败：{err_msg}")
                    last_exc = e
                else:
                    print(f"   自动尝试下一个回退模型...")
                    continue
            else:
                print(f"❌ 模型 '{try_model}' 调用失败：{err_msg}")
                last_exc = e
                break

    if analysis is None or used_model is None:
        msg = f"分析失败: {last_exc}"
        print(msg)
        result["error"] = msg
        return result

    if used_model != primary_model:
        print(f"✅ 最终使用回退模型 '{used_model}' 完成分析（原请求模型 '{primary_model}' 不可用）")

    output_file = input_file.replace('.txt', '_analysis.md')
    print(f"正在保存报告到 '{output_file}'...")
    save_markdown_report(analysis, output_file)
    print(f"完成! 分析报告已保存到 '{output_file}'")

    result["output_file"] = output_file
    result["model_used"] = used_model
    result["success"] = True
    return result

if __name__ == "__main__":
    main()
