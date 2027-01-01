import type { AssetPackManifest, DesktopStateSnapshot } from "../types";

export interface PetCueAction {
  clipId: string;
  bubble: string;
  sound?: string | null;
}

export type BudgetTierId = "full" | "jingling" | "normal" | "frown" | "zero";

export interface BudgetClipDecision extends PetCueAction {
  tier: BudgetTierId;
}

export interface HolidayMatch {
  id: string;
  label: string;
  clips: readonly string[];
  greeting: string;
}

/**
 * 20 leisure play clips available for keyword request and the "随机玩一个" button.
 * (`play_gift` is reserved for memory-approval celebrations and gift keywords.)
 */
export const PLAY_CLIP_CATALOG: ReadonlyArray<{
  clipId: string;
  label: string;
  keywords: readonly string[];
  bubble: string;
}> = [
  {
    clipId: "play_violin",
    label: "拉小提琴",
    keywords: ["小提琴", "提琴", "拉琴", "violin"],
    bubble: "拉一曲星光小夜曲给你听喵~",
  },
  {
    clipId: "play_flute",
    label: "吹长笛",
    keywords: ["笛子", "长笛", "吹笛", "音乐", "flute"],
    bubble: "嘟嘟噜~ 清脆的笛声飘起来啦！",
  },
  {
    clipId: "play_waltz",
    label: "跳华尔兹",
    keywords: ["华尔兹", "圆舞曲", "跳舞", "waltz"],
    bubble: "噔噔噔~ 请欣赏本喵的优雅华尔兹！",
  },
  {
    clipId: "play_swing_dance",
    label: "摇摆舞",
    keywords: ["摇摆舞", "摇摆", "蹦迪", "swing dance"],
    bubble: "跟着节拍左右摇摆~ 活力满满喵！",
  },
  {
    clipId: "play_butterflies",
    label: "追蝴蝶",
    keywords: ["蝴蝶", "扑蝶", "butterfly"],
    bubble: "哇呀小蝴蝶别飞走，停在我耳朵上嘛~",
  },
  {
    clipId: "play_kite",
    label: "放风筝",
    keywords: ["风筝", "放风筝", "kite"],
    bubble: "起风啦！把星光风筝放得高高的~",
  },
  {
    clipId: "play_balloon",
    label: "玩气球",
    keywords: ["气球", "balloon"],
    bubble: "飘呀飘~ 抓紧小气球不要飞上天啦！",
  },
  {
    clipId: "play_swing",
    label: "荡秋千",
    keywords: ["秋千", "荡秋千", "swing"],
    bubble: "呼——荡得高高的，风吹得超舒服喵~",
  },
  {
    clipId: "play_gomoku",
    label: "下五子棋",
    keywords: ["五子棋", "下棋", "围棋", "gomoku"],
    bubble: "落子无悔！本喵这一步可是绝杀哦~",
  },
  {
    clipId: "play_cards",
    label: "打扑克牌",
    keywords: ["打牌", "扑克", "卡牌", "斗地主", "cards"],
    bubble: "洗牌洗牌~ 猜猜本喵藏了几张王牌？",
  },
  {
    clipId: "play_cube",
    label: "拧魔方",
    keywords: ["魔方", "拧魔方", "cube"],
    bubble: "咔哒咔哒…马上就还原六面啦！",
  },
  {
    clipId: "play_juggle",
    label: "玩杂耍",
    keywords: ["杂耍", "抛球", "丢球", "juggle"],
    bubble: "左接右抛~ 看本喵表演绝技不掉球！",
  },
  {
    clipId: "play_top",
    label: "抽陀螺",
    keywords: ["陀螺", "转陀螺", "top"],
    bubble: "咻——小陀螺转得比我还稳喵！",
  },
  {
    clipId: "play_shuttlecock",
    label: "踢毽子",
    keywords: ["毽子", "踢毽子", "shuttlecock"],
    bubble: "一二三四！毽子绝不落地~",
  },
  {
    clipId: "play_watergun",
    label: "滋水枪",
    keywords: ["水枪", "滋水", "打水仗", "watergun"],
    bubble: "咻咻咻！接本喵一记清凉星光水枪~",
  },
  {
    clipId: "play_rocking_horse",
    label: "骑木马",
    keywords: ["木马", "摇摇马", "旋转木马", "rocking"],
    bubble: "驾驾~ 小木马摇呀摇好开心喵！",
  },
  {
    clipId: "play_car",
    label: "开小车",
    keywords: ["小车", "开车", "赛车", "兜风", "car"],
    bubble: "嘀嘀——老司机猫娘发车兜风啦！",
  },
  {
    clipId: "play_animals",
    label: "逗小动物",
    keywords: ["小动物", "小鸟", "小兔", "animals"],
    bubble: "快来快来，跟小动物们贴贴呀~",
  },
  {
    clipId: "play_dove",
    label: "放小白鸽",
    keywords: ["鸽子", "白鸽", "和平鸽", "dove"],
    bubble: "扑棱棱~ 小白鸽带着好运飞来啦！",
  },
  {
    clipId: "play_pop_orb",
    label: "戳光球",
    keywords: ["光球", "能量球", "泡泡球", "orb"],
    bubble: "啵！戳破一颗亮晶晶的星光泡泡~",
  },
];

export const MEMORY_APPROVED_GIFT_ACTION: PetCueAction = {
  clipId: "play_gift",
  bubble: "记进小本本里啦~ 送你一份星光小礼物！",
  sound: "nya",
};

/**
 * 2025-2030 exact lunar festival Gregorian dates (`[month, day]`, 1-indexed)
 * so seasonal/holiday clips trigger accurately offline with zero dependencies.
 */
interface LunarYearTable {
  springFestival: [number, number]; // 正月初一 (window: eve .. day+5)
  lantern: [number, number]; // 正月十五 (window: -1 .. 0)
  dragonBoat: [number, number]; // 五月初五 (window: -1 .. 0)
  qixi: [number, number]; // 七月初七
  zhongyuan: [number, number]; // 七月十五
  midAutumn: [number, number]; // 八月十五 (window: -1 .. 0)
  chongyang: [number, number]; // 九月初九
  laba: [number, number]; // 腊月初八 (falls in Jan of next Gregorian year or Dec)
}

const LUNAR_FESTIVALS_BY_YEAR: Record<number, LunarYearTable> = {
  2025: {
    springFestival: [1, 29],
    lantern: [2, 12],
    dragonBoat: [5, 31],
    qixi: [8, 29],
    zhongyuan: [9, 6],
    midAutumn: [10, 6],
    chongyang: [10, 29],
    laba: [1, 7],
  },
  2026: {
    springFestival: [2, 17],
    lantern: [3, 3],
    dragonBoat: [6, 19],
    qixi: [8, 19],
    zhongyuan: [8, 27],
    midAutumn: [9, 25],
    chongyang: [10, 18],
    laba: [1, 26],
  },
  2027: {
    springFestival: [2, 6],
    lantern: [2, 20],
    dragonBoat: [6, 9],
    qixi: [8, 8],
    zhongyuan: [8, 16],
    midAutumn: [9, 15],
    chongyang: [10, 8],
    laba: [1, 15],
  },
  2028: {
    springFestival: [1, 26],
    lantern: [2, 9],
    dragonBoat: [5, 28],
    qixi: [8, 26],
    zhongyuan: [9, 3],
    midAutumn: [10, 3],
    chongyang: [10, 26],
    laba: [1, 4],
  },
  2029: {
    springFestival: [2, 13],
    lantern: [2, 27],
    dragonBoat: [6, 16],
    qixi: [8, 15],
    zhongyuan: [8, 23],
    midAutumn: [9, 22],
    chongyang: [10, 16],
    laba: [1, 22],
  },
  2030: {
    springFestival: [2, 3],
    lantern: [2, 17],
    dragonBoat: [6, 5],
    qixi: [8, 5],
    zhongyuan: [8, 13],
    midAutumn: [9, 12],
    chongyang: [10, 5],
    laba: [1, 11],
  },
};

function dayDiffFromGregorian(
  date: Date,
  targetMonth: number,
  targetDay: number,
): number {
  const cur = Date.UTC(date.getFullYear(), date.getMonth(), date.getDate());
  const tgt = Date.UTC(date.getFullYear(), targetMonth - 1, targetDay);
  return Math.round((cur - tgt) / 86_400_000);
}

export function getActiveHolidayMatch(date: Date = new Date()): HolidayMatch | null {
  const year = date.getFullYear();
  const month = date.getMonth() + 1;
  const day = date.getDate();

  // Fixed Gregorian holidays
  if (month === 4 && day >= 4 && day <= 6) {
    return {
      id: "qingming",
      label: "清明",
      clips: ["sea_qingtuan"],
      greeting: "清明踏青时节，来一颗软糯青团吧喵~",
    };
  }
  if (month === 10 && (day === 30 || day === 31)) {
    return {
      id: "halloween",
      label: "万圣节",
      clips: ["sea_pumpkin", "sea_ghost"],
      greeting: "不给糖就捣蛋！本喵变身南瓜小幽灵啦~",
    };
  }
  if (month === 12 && (day === 24 || day === 25)) {
    return {
      id: "christmas",
      label: "圣诞节",
      clips: ["sea_christmas"],
      greeting: "叮叮当~ 圣诞快乐！袜子里塞满好运啦喵",
    };
  }

  const table = LUNAR_FESTIVALS_BY_YEAR[year];
  if (!table) {
    return null;
  }

  const sfDiff = dayDiffFromGregorian(date, table.springFestival[0], table.springFestival[1]);
  if (sfDiff >= -1 && sfDiff <= 5) {
    return {
      id: "spring_festival",
      label: "春节",
      clips: ["sea_fu", "sea_hongbao", "sea_lion_dance", "sea_dumpling", "sea_niangao"],
      greeting: "新年快乐喵！福字贴好、红包鼓鼓、万事如意~",
    };
  }
  const lanternDiff = dayDiffFromGregorian(date, table.lantern[0], table.lantern[1]);
  if (lanternDiff >= -1 && lanternDiff <= 0) {
    return {
      id: "lantern",
      label: "元宵节",
      clips: ["sea_tangyuan", "sea_sky_lantern"],
      greeting: "元宵节快乐~ 吃碗热乎汤圆，一起放孔明灯呀！",
    };
  }
  const dbDiff = dayDiffFromGregorian(date, table.dragonBoat[0], table.dragonBoat[1]);
  if (dbDiff >= -1 && dbDiff <= 0) {
    return {
      id: "dragon_boat",
      label: "端午节",
      clips: ["sea_zongzi"],
      greeting: "端午安康喵！今天你选甜粽还是咸粽呀？",
    };
  }
  if (dayDiffFromGregorian(date, table.qixi[0], table.qixi[1]) === 0) {
    return {
      id: "qixi",
      label: "七夕",
      clips: ["sea_qixi"],
      greeting: "七夕星河亮晶晶的，本喵陪你一起看星星~",
    };
  }
  if (dayDiffFromGregorian(date, table.zhongyuan[0], table.zhongyuan[1]) === 0) {
    return {
      id: "zhongyuan",
      label: "中元节",
      clips: ["sea_river_lantern"],
      greeting: "放一盏温柔小河灯，愿思念与平安随风而去~",
    };
  }
  const maDiff = dayDiffFromGregorian(date, table.midAutumn[0], table.midAutumn[1]);
  if (maDiff >= -1 && maDiff <= 0) {
    return {
      id: "mid_autumn",
      label: "中秋节",
      clips: ["sea_mooncake"],
      greeting: "中秋团圆夜~ 分你一半圆滚滚的星光月饼喵！",
    };
  }
  if (dayDiffFromGregorian(date, table.chongyang[0], table.chongyang[1]) === 0) {
    return {
      id: "chongyang",
      label: "重阳节",
      clips: ["sea_chongyang", "sea_chrysanthemum"],
      greeting: "重阳登高赏菊~ 愿你岁岁安康、步步高升！",
    };
  }
  if (dayDiffFromGregorian(date, table.laba[0], table.laba[1]) === 0) {
    return {
      id: "laba",
      label: "腊八节",
      clips: ["sea_laba"],
      greeting: "过了腊八就是年~ 喝碗热腾腾的腊八粥暖暖身子！",
    };
  }
  return null;
}

export function getActiveSeasonClips(date: Date = new Date()): readonly string[] {
  const month = date.getMonth() + 1;
  if (month >= 9 && month <= 11) {
    return ["sea_leaves"];
  }
  if (month === 12 || month === 1 || month === 2) {
    return ["sea_snowman"];
  }
  return [];
}

/**
 * 5-tier Token Budget reaction mapping (`bal_full` .. `bal_zero`).
 */
export function resolveBudgetClip(utilizationRatio: number): BudgetClipDecision {
  const r = Number.isFinite(utilizationRatio) ? Math.max(0, utilizationRatio) : 0;
  if (r < 0.35) {
    return {
      tier: "full",
      clipId: "bal_full",
      bubble: "今日预算超充足，星光能量满格喵~",
    };
  }
  if (r < 0.65) {
    return {
      tier: "jingling",
      clipId: "bal_jingling",
      bubble: "叮当叮当~ 额度还很宽裕，放心聊！",
    };
  }
  if (r < 0.85) {
    return {
      tier: "normal",
      clipId: "bal_normal",
      bubble: "预算用过半啦，节奏稳稳掌控中~",
    };
  }
  if (r < 0.95) {
    return {
      tier: "frown",
      clipId: "bal_frown",
      bubble: "唔…额度有点紧张了，省着点花喵",
    };
  }
  return {
    tier: "zero",
    clipId: "bal_zero",
    bubble: "预算快见底啦！留好主人私聊保留额~",
  };
}

const SEASONAL_KEYWORD_ACTIONS: ReadonlyArray<{
  clipId: string;
  keywords: readonly string[];
  bubble: string;
}> = [
  { clipId: "sea_fu", keywords: ["福字", "贴福", "春节", "新年"], bubble: "福到啦~ 贴张大福字讨个好彩头！" },
  { clipId: "sea_hongbao", keywords: ["红包", "压岁钱", "发财"], bubble: "恭喜发财~ 本喵给你递个星光大红包！" },
  { clipId: "sea_lion_dance", keywords: ["舞狮", "醒狮"], bubble: "咚咚锵！本喵来一段威风凛凛的小舞狮~" },
  { clipId: "sea_dumpling", keywords: ["饺子", "水饺"], bubble: "热气腾腾的饺子出锅啦，小心烫嘴喵~" },
  { clipId: "sea_niangao", keywords: ["年糕"], bubble: "软糯香甜的年糕，吃了年年高升哦！" },
  { clipId: "sea_tangyuan", keywords: ["元宵", "汤圆"], bubble: "白白胖胖的黑芝麻汤圆来一颗吗？" },
  { clipId: "sea_sky_lantern", keywords: ["孔明灯", "天灯"], bubble: "把心愿写在孔明灯上，缓缓升向夜空~" },
  { clipId: "sea_qingtuan", keywords: ["清明", "青团"], bubble: "艾草香香的软糯青团，春天的味道喵~" },
  { clipId: "sea_zongzi", keywords: ["端午", "粽子"], bubble: "剥开一颗清香粽子，端午安康呀！" },
  { clipId: "sea_qixi", keywords: ["七夕", "鹊桥"], bubble: "七夕星河闪烁，本喵永远守着你~" },
  { clipId: "sea_river_lantern", keywords: ["中元", "河灯", "水灯"], bubble: "点亮一盏温柔河灯，顺流寄去祈愿~" },
  { clipId: "sea_mooncake", keywords: ["中秋", "月饼", "赏月"], bubble: "月儿圆圆~ 一起分一块星光月饼吧喵！" },
  { clipId: "sea_chongyang", keywords: ["重阳", "登高"], bubble: "重阳登高望远，秋风好清爽呀~" },
  { clipId: "sea_chrysanthemum", keywords: ["菊花", "赏菊"], bubble: "金灿灿的秋菊开得正盛呢喵~" },
  { clipId: "sea_laba", keywords: ["腊八", "腊八粥"], bubble: "热乎乎的腊八粥，喝完浑身暖洋洋~" },
  { clipId: "sea_pumpkin", keywords: ["万圣", "南瓜"], bubble: "嘿嘿，点亮一颗会笑的小南瓜灯！" },
  { clipId: "sea_ghost", keywords: ["幽灵", "捣蛋", "小鬼"], bubble: "呜哇~ 调皮小幽灵出没，吓到你没有？" },
  { clipId: "sea_christmas", keywords: ["圣诞", "圣诞树", "christmas"], bubble: "圣诞快乐喵！铃儿响叮当，礼物送到~" },
  { clipId: "sea_leaves", keywords: ["落叶", "枫叶", "秋天"], bubble: "沙沙沙~ 接住一片飘落的金黄秋叶！" },
  { clipId: "sea_snowman", keywords: ["雪人", "下雪", "冬天", "堆雪人"], bubble: "滚一个圆滚滚的小雪人陪我们玩喵~" },
  { clipId: "play_gift", keywords: ["礼物", "送礼", "惊喜", "gift"], bubble: "铛铛~ 藏了好久的星光小礼物送给你！" },
];

/**
 * Matches user private-chat text against all 20 `play_*`, `play_gift`, and 20 `sea_*`
 * keyword triggers (0-Token, pure local, gracefully returns `null` if clip is missing).
 */
export function matchChatKeywordAction(
  text: string,
  manifest: AssetPackManifest,
): PetCueAction | null {
  const normalized = text.trim().toLowerCase();
  if (!normalized) {
    return null;
  }

  for (const item of PLAY_CLIP_CATALOG) {
    if (!(item.clipId in manifest.clips)) {
      continue;
    }
    if (item.keywords.some((kw) => normalized.includes(kw.toLowerCase()))) {
      return { clipId: item.clipId, bubble: item.bubble };
    }
  }

  for (const item of SEASONAL_KEYWORD_ACTIONS) {
    if (!(item.clipId in manifest.clips)) {
      continue;
    }
    if (item.keywords.some((kw) => normalized.includes(kw.toLowerCase()))) {
      return { clipId: item.clipId, bubble: item.bubble };
    }
  }

  return null;
}

/**
 * Picks a non-repeating random play clip from the 20 `play_*` catalog
 * (degrading gracefully if a stripped pack omits extended play clips).
 */
export function pickRandomPlayAction(
  manifest: AssetPackManifest,
  recentClipIds: readonly string[],
  rng: () => number = Math.random,
): PetCueAction | null {
  const available = PLAY_CLIP_CATALOG.filter((item) => item.clipId in manifest.clips);
  if (available.length === 0) {
    return null;
  }
  const fresh = available.filter((item) => !recentClipIds.includes(item.clipId));
  const pool = fresh.length > 0 ? fresh : available;
  const raw = rng();
  const clamped = Number.isFinite(raw) ? Math.max(0, Math.min(0.999999, raw)) : 0;
  const chosen = pool[Math.floor(clamped * pool.length)] ?? pool[0];
  return {
    clipId: chosen.clipId,
    bubble: chosen.bubble,
  };
}

export interface ContextualAmbientInput {
  manifest: AssetPackManifest;
  snapshot: DesktopStateSnapshot | null;
  now: Date;
  idleWithoutInteractionSec: number;
  idleWithoutFeedSec: number;
}

/**
 * Builds the calm contextual ambient candidate clips for the current time, vitals,
 * idle duration, season, and active holiday — keeping ambient cadence restrained
 * while naturally surfacing all 8 daily-life clips and 20 seasonal clips.
 */
export function collectContextualAmbientClips(
  input: ContextualAmbientInput,
): string[] {
  const { manifest, snapshot, now, idleWithoutInteractionSec, idleWithoutFeedSec } = input;
  const clips: string[] = [];
  const addIfPresent = (id: string) => {
    if (id in manifest.clips && !clips.includes(id)) {
      clips.push(id);
    }
  };

  const hour = now.getHours();
  const minute = now.getMinutes();
  const minuteOfDay = hour * 60 + minute;
  const month = now.getMonth() + 1;
  const satiety = snapshot?.levels?.satiety ?? 70;
  const mood = snapshot?.levels?.mood ?? 65;

  // 1. Morning (07:00-09:00) & bedtime (22:00-23:59) brushing teeth
  if ((hour >= 7 && hour < 9) || hour >= 22) {
    addIfPresent("act_brush_teeth");
  }

  // 2. Mealtime (11:30-13:00 / 17:30-19:00) or hungry (< 35)
  const isMealtime =
    (minuteOfDay >= 11 * 60 + 30 && minuteOfDay <= 13 * 60) ||
    (minuteOfDay >= 17 * 60 + 30 && minuteOfDay <= 19 * 60);
  if (satiety < 35 || isMealtime) {
    addIfPresent("txt_what_eat");
  }

  // 3. Very hungry (< 25) and long without feeding (>= 15 min) -> sneaky snack
  if (satiety < 25 && idleWithoutFeedSec >= 900) {
    addIfPresent("act_sneak_snack");
  }

  // 4. Long unattended (>= 10 min without interaction) -> gentle knock / wipe screen
  if (idleWithoutInteractionSec >= 600) {
    addIfPresent("act_knock");
    addIfPresent("whisper_wipe");
  }

  // 5. Summer afternoon (Jun-Aug, 12:00-17:00) -> fanning
  if (month >= 6 && month <= 8 && hour >= 12 && hour < 17) {
    addIfPresent("act_fan");
  }

  // 6. High mood (>= 82) -> trying cute outfits
  if (mood >= 82) {
    addIfPresent("act_outfit_try");
  }

  // 7. Active holiday clips (exact festival dates only)
  const holiday = getActiveHolidayMatch(now);
  if (holiday) {
    for (const id of holiday.clips) {
      addIfPresent(id);
    }
  }

  // 8. Active autumn / winter seasonal clips
  for (const id of getActiveSeasonClips(now)) {
    addIfPresent(id);
  }

  return clips;
}

export function getAmbientClipBubbleHint(clipId: string): string | null {
  switch (clipId) {
    case "txt_what_eat":
      return "唔…肚子咕噜响啦，今天吃点什么好呢？";
    case "act_sneak_snack":
      return "嘘…趁主公没注意偷偷啃一口小饼干！";
    case "act_knock":
      return "咚咚~ 忙完一阵子啦，记得活动一下肩膀哦";
    case "whisper_wipe":
      return "帮主公把屏幕擦得亮晶晶的喵~";
    case "act_brush_teeth":
      return "刷刷刷~ 养成乖宝宝护牙好习惯！";
    case "act_fan":
      return "呼呼~ 夏天午后扇扇风凉快多了喵";
    case "act_outfit_try":
      return "心情超好~ 换套小裙子转个圈给你看！";
    default:
      return null;
  }
}
