import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from tg_bot import database


BUILTIN_RULES_TEXT = (
    "<b>內建辨識範圍</b>\n"
    "博彩導流：哈希競猜、鏈上賭場等主題，配合充值、返佣、進群等招攬內容。\n"
    "刷單與招募：日結刷單、跑分招募、成品號交易等話術，配合聯繫、領取等行動要求。\n\n"
    "<b>這些不會單獨觸發</b>\n"
    "哈希、USDT、兼職、連結等普通詞語不會單獨被當作廣告；舉報、求助和討論優先保留。\n\n"
    "<b>示例話術（保留原文）</b>\n"
    "「幸运哈希开桌，首充有奖励，进群领取额度。」\n"
    "「刷单日结，联系领取任务。」\n\n"
    "上述文案與組合規則由本專案獨立編寫，沒有導入第三方詞庫。"
)

GAMBLING = ("哈希竞猜", "哈希博彩", "哈希单双", "哈希大小", "幸运哈希", "区块链彩票", "时时彩", "哈希投注", "哈希下注", "链上赌场")
PROMOTIONS = ("注册送", "充值送", "首充", "返佣", "包赔", "返水", "秒提", "充值奖励")
CALLS_TO_ACTION = ("进群领取", "入群领取", "私聊领取", "联系客服", "联系领取", "加群领取")
SOLICITATION = PROMOTIONS + CALLS_TO_ACTION + ("代理招募", "下注", "投注", "进群")
SCHEMES = ("刷单返佣", "跑分招募", "出售成品号", "免押金兼职", "日结刷单", "成品号批发", "刷单日结")
CONTACT = ("联系", "私聊", "加群", "进群", "招募", "领取")
DISCUSSION = ("有人发", "有人给", "收到广告", "收到的广告", "收到一条", "举报", "屏蔽", "拦截", "诈骗", "别信", "不要相信", "怎么防", "如何防", "是什么意思", "是什么", "这是广告", "骗局", "是真的吗")
LINKS = re.compile(r"(?<![\w@.-])(?:https?://[^\s<>\"'，。！？（）]+|(?:[\w-]+\.)+[\w-]{2,63}(?:/[^\s<>\"'，。！？（）]*)?)", re.IGNORECASE)


VARIANTS = str.maketrans(
    "競獎勵進領單結聯繫賭場註冊賠號賣騙舉報開額傳訊羣廣貼帳錢資現儲幣運雙區塊鏈時職務發給別麼攔詐這條獲優認體傭個剛請幫嗎種類",
    "竞奖励进领单结联系赌场注册赔号卖骗举报开额传讯群广贴帐钱资现储币运双区块链时职务发给别么拦诈这条获优认体佣个刚请帮吗种类",
)
REPORT = re.compile(r"^(?:(?:这是|我要|我想)?举报|求助|科普):")
HELP = re.compile(r"(?:怎么|如何|请帮我)(?:屏蔽|拦截|举报|防止|防范)(?:这种|这些|这类)?(?:广告|消息|诈骗)?[呢啊吗?!.。]*$")


def normalize(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold()
                   if not char.isspace() and unicodedata.category(char) != "Cf").translate(VARIANTS)


def read_rules(db_path: Path) -> list[tuple[str, str]]:
    return [(row["kind"], row["value"]) for row in database.fetchall(
        db_path, "SELECT kind,value FROM moderation_rules ORDER BY kind,value")]


def format_rules(db_path: Path) -> str:
    return "\n".join(("詞語：" if kind == "phrase" else "域名：") + value for kind, value in read_rules(db_path))


def replace_rules(db_path: Path, text: str) -> int:
    if len(text) > 3000:
        raise ValueError("規則總長度不能超過 3000 個字符")
    rules: set[tuple[str, str]] = set()
    if text.strip() != "清空":
        for line in text.splitlines():
            if not line.strip():
                continue
            kind, separator, value = line.strip().replace("：", ":", 1).partition(":")
            kind = "詞語" if kind == "词语" else kind
            value = value.strip()
            if not separator or kind not in {"詞語", "域名"} or not 2 <= len(value) <= 160:
                raise ValueError("每行使用「詞語：廣告短語」或「域名：example.com」，內容長度為 2 至 160 字符")
            if kind == "域名":
                try:
                    value = value.rstrip(".").encode("idna").decode("ascii").lower()
                except UnicodeError as exc:
                    raise ValueError("域名格式不正確") from exc
                labels = value.split(".")
                if len(labels) < 2 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
                    raise ValueError("只填寫域名，不包含協議、端口或路徑")
                rules.add(("domain", value))
            else:
                if len(normalize(value)) < 2:
                    raise ValueError("廣告短語至少包含兩個可見字符")
                rules.add(("phrase", value))
    if len(rules) > 30:
        raise ValueError("最多儲存 30 條自訂規則")
    with database.connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM moderation_rules")
        conn.executemany("INSERT INTO moderation_rules(kind,value) VALUES(?,?)", sorted(rules))
        conn.commit()
    return len(rules)


def check_custom(db_path: Path, text: str) -> str | None:
    normalized = normalize(text)
    rules = read_rules(db_path)
    for kind, value in rules:
        if kind == "domain":
            link_text = "".join(char for char in unicodedata.normalize("NFKC", text)
                                if unicodedata.category(char) != "Cf")
            for token in LINKS.findall(link_text):
                try:
                    token = token.rstrip(".,!?;:)]}")
                    host = urlsplit(token if "://" in token else "https://" + token).hostname or ""
                    host = host.rstrip(".").encode("idna").decode("ascii").lower()
                except (ValueError, UnicodeError):
                    continue
                if host == value or host.endswith("." + value):
                    return "命中自訂廣告域名"
    if any(kind == "phrase" and normalize(value) in normalized for kind, value in rules):
        return "命中自訂廣告短語"


def check_builtin(text: str) -> str | None:
    normalized = normalize(text)
    # Explicit reports can quote a complete pitch. A stray disclaimer cannot excuse one.
    if REPORT.match(normalized) or HELP.search(normalized):
        return None
    if any(word in normalized for word in DISCUSSION):
        offers = sum(word in normalized for word in PROMOTIONS)
        if not (any(word in normalized for word in CALLS_TO_ACTION) or offers >= 2
                or any(word in normalized for word in ("注册送", "充值送", "首充送", "首充有奖"))
                or (offers and any(word in normalized for word in CONTACT))):
            return None
    if any(topic in normalized and any(word in normalized.replace(topic, "") for word in SOLICITATION)
           for topic in GAMBLING):
        return "疑似博彩推廣話術"
    if any(word in normalized for word in SCHEMES) and any(word in normalized for word in CONTACT):
        return "疑似返佣或招募推廣"
    return None


def check(db_path: Path, text: str) -> str | None:
    return check_custom(db_path, text) or check_builtin(text)
