from main import STATIC_DATA_DIR, get_team_report, save_static_report


print("📦 正在提取本周最新战报...")
# 抓取过去 7 天的数据并归档生成 latest.json / history / index.json
report_data = get_team_report(days=7)
index_info = save_static_report(report_data, data_dir=STATIC_DATA_DIR)

print(f"✅ {STATIC_DATA_DIR}/latest.json 与历史归档 ({index_info['latest']}) 生成成功！")
