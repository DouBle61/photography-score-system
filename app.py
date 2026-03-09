import streamlit as st
import sqlite3
import json
import pandas as pd
from datetime import datetime
from streamlit_sortables import sort_items

# ====================== 数据库初始化 ======================
def init_db():
    conn = sqlite3.connect('scores.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, group_num INTEGER)''')
    c.execute('''CREATE TABLE IF NOT EXISTS submissions (id INTEGER PRIMARY KEY, week INTEGER, name TEXT, voter_group INTEGER, ranking TEXT, submit_time TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS week_results (week INTEGER PRIMARY KEY, final_scores TEXT, contributions TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS group_totals (group_num INTEGER PRIMARY KEY, total_score INTEGER DEFAULT 0)''')
    c.execute('''CREATE TABLE IF NOT EXISTS user_totals (name TEXT PRIMARY KEY, group_num INTEGER, total_score INTEGER DEFAULT 0)''')
    c.execute('''CREATE TABLE IF NOT EXISTS bonus_records (id INTEGER PRIMARY KEY, week INTEGER, from_name TEXT, to_name TEXT, points INTEGER, time TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value INTEGER)''')
    c.execute("INSERT OR IGNORE INTO config (key, value) VALUES ('current_week', 1)")
    conn.commit()
    conn.close()

# ====================== 🌟 全局重算引擎（已更新加分逻辑） ======================
def rebuild_totals():
    """
    核心逻辑：
    1. 个人总分 = 小组本周最终得分(10-4) + 个人获得的老师加分(2分)
    2. 小组总分 = 小组本周最终得分(10-4) （不再包含个人的加分）
    """
    conn = sqlite3.connect('scores.db')
    
    # 1. 彻底清空现有的总分表
    conn.execute("DELETE FROM group_totals")
    conn.execute("DELETE FROM user_totals")
    
    # 2. 重新初始化小组表
    for g in range(1, 8):
        conn.execute("INSERT INTO group_totals (group_num, total_score) VALUES (?, 0)", (g,))
    
    # 3. 初始化个人表
    users = pd.read_sql_query("SELECT name, group_num FROM users", conn)
    for _, u in users.iterrows():
        conn.execute("INSERT INTO user_totals (name, group_num, total_score) VALUES (?, ?, 0)", 
                     (u['name'], u['group_num']))
                     
    # 4. 汇总所有周的【最终得分 (10-4)】
    week_scores = {g: 0 for g in range(1, 8)}
    results = pd.read_sql_query("SELECT final_scores FROM week_results", conn)
    for _, row in results.iterrows():
        scores = json.loads(row['final_scores']) 
        for g_str, score in scores.items():
            g = int(g_str)
            week_scores[g] += score
            
    # 5. 分发【小组基础分】
    for g, base_score in week_scores.items():
        conn.execute("UPDATE group_totals SET total_score = total_score + ? WHERE group_num=?", (base_score, g))
        conn.execute("UPDATE user_totals SET total_score = total_score + ? WHERE group_num=?", (base_score, g))
        
    # 6. 计算老师的【个人附加分】（剥离小组联动）
    bonuses = pd.read_sql_query("SELECT to_name, points FROM bonus_records", conn)
    for _, row in bonuses.iterrows():
        to_name = row['to_name']
        pts = row['points']
        
        # 仅仅给个人单独加上分数，不再给小组加分！
        conn.execute("UPDATE user_totals SET total_score = total_score + ? WHERE name=?", (pts, to_name))
            
    conn.commit()
    conn.close()

init_db()
rebuild_totals()

# ====================== 辅助函数 ======================
def get_db():
    return sqlite3.connect('scores.db')

def is_assistant(name):
    return name in ["郑雪", "樊华"]

def get_current_week():
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT value FROM config WHERE key='current_week'")
    week = c.fetchone()[0]
    conn.close()
    return week

def set_current_week(week):
    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE config SET value=? WHERE key='current_week'", (week,))
    conn.commit()
    conn.close()

# ====================== 核心操作函数（全新两级并列映射引擎） ======================
def calculate_week_result(week):
    conn = get_db()
    subs = pd.read_sql_query("SELECT * FROM submissions WHERE week=?", conn, params=(week,))
    if subs.empty:
        conn.close()
        return False, "本周无人提交，无法计算"

    # [内部核心函数]：带“并列取最高”原则的排名映射器
    def rank_with_ties(score_dict):
        """
        接收 {group_id: sum_score} 字典，输出 {group_id: 10_to_4_score}
        并列规则：占据名次的最高可用分。比如并列占 5、4 分位置，则都拿 5 分。
        """
        sorted_groups = sorted(score_dict.keys(), key=lambda k: score_dict[k], reverse=True)
        assigned = {}
        available_scores = [10, 9, 8, 7, 6, 5, 4]
        i = 0
        while i < len(sorted_groups):
            current_val = score_dict[sorted_groups[i]]
            tied_groups = [sorted_groups[i]]
            
            # 找到所有同分并列的小组
            j = i + 1
            while j < len(sorted_groups) and score_dict[sorted_groups[j]] == current_val:
                tied_groups.append(sorted_groups[j])
                j += 1
            
            # 按照并列队列的起点 i，取可用分数的最高值
            score = available_scores[i] if i < len(available_scores) else 0
            
            for g in tied_groups:
                assigned[g] = score
            i = j # 跳过所有已经处理过的并列组
        return assigned
        
    voter_map = {g: subs[subs['voter_group']==g] for g in range(1,8)}
    group_votes = {} 
    
    # 【第一级算分】：组内互评汇总 -> 映射为 10-4
    for voter_g in range(1,8):
        votes = voter_map.get(voter_g)
        if votes is None or len(votes)==0: continue
        
        sum_map = {g: 0 for g in range(1,8)}
        for _, row in votes.iterrows():
            ranking = json.loads(row['ranking'])
            for pos, g in enumerate(ranking):
                sum_map[g] += (10 - pos)
                
        # 生成该小组的统一投票分 (10-4)
        group_votes[voter_g] = rank_with_ties(sum_map)
        
    if not group_votes:
        conn.close()
        return False, "无有效计算数据"

    # 【第二级算分】：全班各组投票汇总
    inter_group_sums = {g: 0 for g in range(1,8)}
    for voter_g, assigned_scores in group_votes.items():
        for g, score in assigned_scores.items():
            inter_group_sums[g] += score
            
    # 全班总排名，再次映射成最终获得的 (10-4) 分
    final_scores = rank_with_ties(inter_group_sums)
    
    # 存入数据库
    conn.execute("INSERT OR REPLACE INTO week_results (week, final_scores, contributions) VALUES (?, ?, ?)",
                 (week, json.dumps(final_scores), json.dumps(group_votes)))
    conn.commit()
    conn.close()
    
    # 触发全局精确对账重算
    rebuild_totals()
    return True, "两级算分完成！本周 10-4 最终得分已生成。"

def reset_week(week):
    conn = get_db()
    conn.execute("DELETE FROM submissions WHERE week=?", (week,))
    conn.execute("DELETE FROM week_results WHERE week=?", (week,))
    conn.execute("DELETE FROM bonus_records WHERE week=?", (week,))
    conn.commit()
    conn.close()
    rebuild_totals()

def add_bonus(from_name, to_name, week):
    conn = get_db()
    row = pd.read_sql_query("SELECT group_num FROM users WHERE name=?", conn, params=(to_name,))
    if row.empty:
        conn.close()
        return False
        
    # 修改：插入加分为 2 分
    conn.execute("INSERT INTO bonus_records (week, from_name, to_name, points, time) VALUES (?,?,?,?,?)",
                 (week, from_name, to_name, 2, datetime.now().isoformat()))
    conn.commit()
    conn.close()
    rebuild_totals()
    return True

# ====================== 主界面 ======================
st.set_page_config(page_title="摄影课互评", page_icon="📸", layout="centered")
st.title("📸 摄影课小组互评打分系统")

if 'user' not in st.session_state:
    st.session_state.user = None
    st.session_state.group = None

with st.sidebar:
    st.header("👤 用户登录")
    if st.session_state.user is None:
        name = st.text_input("输入你的姓名")
        group = st.selectbox("所属小组", [f"第{i}组" for i in range(1,8)])
        group_num = int(group[1])
        
        if st.button("登录 / 注册", type="primary"):
            if name:
                conn = get_db()
                conn.execute("INSERT OR IGNORE INTO users (name, group_num) VALUES (?, ?)", (name, group_num))
                conn.commit()
                conn.close()
                rebuild_totals()
                st.session_state.user = name
                st.session_state.group = group_num
                st.rerun()
    else:
        st.success(f"已登录：{st.session_state.user}（第{st.session_state.group}组）")
        if st.button("切换用户"):
            st.session_state.user = None
            st.rerun()

if st.session_state.user is None:
    st.info("请在左侧栏填写信息登录以使用系统")
    st.stop()

user_name = st.session_state.user
user_group = st.session_state.group
current_week = get_current_week()

tab1, tab2, tab3 = st.tabs(["📝 本周打分", "🏆 成绩排行", "🔧 助教控制台"])

with tab1:
    st.subheader(f"第 {current_week} 周 摄影课互评")
    conn = get_db()
    submitted = pd.read_sql_query("SELECT * FROM submissions WHERE week=? AND name=?", conn, params=(current_week, user_name))
    conn.close()
    
    if not submitted.empty:
        st.success("✅ 你本周已提交过打分，感谢参与！")
        st.json(json.loads(submitted.iloc[0]['ranking']))
    else:
        st.write("长按并拖拽下方小组卡片进行 1~7 名排序")
        groups = [f"第{i}组" for i in range(1,8)]
        group_ids = list(range(1,8))
        
        sorted_groups = sort_items(items=groups, header="拖拽排序（上方第1名为最高分）", key="ranking_sort")
        
        if st.button("🚀 提交我的排序", type="primary"):
            ranking = [group_ids[groups.index(g)] for g in sorted_groups]
            conn = get_db()
            conn.execute("INSERT INTO submissions (week, name, voter_group, ranking, submit_time) VALUES (?, ?, ?, ?, ?)",
                         (current_week, user_name, user_group, json.dumps(ranking), datetime.now().isoformat()))
            conn.commit()
            conn.close()
            st.success("提交成功！")
            st.rerun()

with tab2:
    st.subheader("🏆 成绩排行")
    subtab1, subtab2 = st.tabs(["📊 小组总排行", "🎓 个人总排行"])
    with subtab1:
        conn = get_db()
        df_group = pd.read_sql_query("SELECT * FROM group_totals ORDER BY total_score DESC", conn)
        conn.close()
        df_group['group_num'] = "第 " + df_group['group_num'].astype(str) + " 组"
        st.dataframe(df_group.rename(columns={"group_num":"小组", "total_score":"学期总分"}), use_container_width=True, hide_index=True)
    with subtab2:
        conn = get_db()
        df_user = pd.read_sql_query("SELECT name, group_num, total_score FROM user_totals ORDER BY total_score DESC", conn)
        conn.close()
        df_user['group_num'] = "第 " + df_user['group_num'].astype(str) + " 组"
        st.dataframe(df_user.rename(columns={"name":"姓名", "group_num":"所属小组", "total_score":"学期总分"}), use_container_width=True, hide_index=True)

with tab3:
    if not is_assistant(user_name):
        st.error("🔒 只有助教（郑雪 或 樊华）才能看到此控制台")
    else:
        st.success("🔧 助教模式已开启（搭载双级并列赋分引擎）")
        
        col1, col2 = st.columns(2)
        
        with col1:
            with st.expander("✅ 计算本周成绩"):
                st.write(f"当前是第 **{current_week}** 周。")
                if st.button("确认立即计算", key="calc_btn", type="primary"):
                    success, msg = calculate_week_result(current_week)
                    if success:
                        st.success(msg)
                    else:
                        st.warning(msg)
                    st.rerun()
                    
            with st.expander("➕ 老师特权加分 (+2)"):
                target_name = st.text_input("要加分的同学姓名", key="bonus_input")
                if st.button("确认加分", key="bonus_btn", type="primary"):
                    if target_name:
                        if add_bonus(user_name, target_name, current_week):
                            st.success(f"已为 {target_name} 独立加 2 分！")
                            st.rerun()
                        else:
                            st.error("❌ 未找到该同学记录，请核对姓名！")

        with col2:
            with st.expander("🔄 重置本周打分"):
                st.error("⚠️ 将清空本周提交并连带撤回本周的加分。")
                if st.button("确认重置本周", key="reset_btn"):
                    reset_week(current_week)
                    st.success("本周数据已清零，总分已自动重新核对！")
                    st.rerun()
                    
            with st.expander("📅 开启下一周"):
                st.write(f"系统将进入第 **{current_week + 1}** 周。")
                if st.button("确认开启", key="next_btn", type="primary"):
                    set_current_week(current_week + 1)
                    st.success(f"已开启！")
                    st.rerun()

st.caption("最新版：两级 10-4 映射 + 并列最高分原则 • 老师加分仅限个人")