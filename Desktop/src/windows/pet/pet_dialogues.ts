/**
 * Pure frontend 0-Token local dialogue bank for the MUAI desktop companion.
 * Zero LLM / network calls; avoids immediate repeats via a rolling history ring.
 */

export type PetDialogueCategory =
  | "tap_head"
  | "tap_cheek"
  | "tap_body"
  | "double_tap"
  | "stroke"
  | "drag"
  | "land"
  | "dock_snap"
  | "dock_peek"
  | "feed_ok"
  | "feed_stuffed"
  | "stroll_start"
  | "stroll_bounce"
  | "ambient";

export type DayPeriod = "morning" | "afternoon" | "evening" | "late_night";

const SCENE_LINES: Record<Exclude<PetDialogueCategory, "ambient">, readonly string[]> = {
  tap_head: [
    "喵呜~ 摸摸头要给小鱼干的哦",
    "耳朵都竖起来啦，再轻点拍嘛",
    "唔…发型差点被你揉乱了啦！",
    "哼哼，勉强让你摸一下头顶好啦",
    "检测到主公手心温度，电量+1%~",
    "再拍头的话本喵要长不高了喵！",
    "耳朵尖尖有点痒耶…嘻嘻",
  ],
  tap_cheek: [
    "诶呀！脸颊不可以随便捏的啦",
    "软乎乎的吧？但只许戳一下下！",
    "唔姆…戳出小酒窝了啦",
    "脸都要被你戳红了喵~",
    "别捏啦，嘴里没藏小零食！",
    "脸颊弹性测试通过~ 满分！",
  ],
  tap_body: [
    "呀！好痒好痒，别戳腰啦！",
    "呜哇~ 偷袭本喵可是要负责的",
    "戳来戳去的，是不是想找我玩？",
    "裙摆都被你戳皱了啦喵~",
    "诶嘿，捕捉到一只爱戳戳的手！",
    "本喵护体星光启动——弹开！",
  ],
  double_tap: [
    "连点两下是紧急呼叫本喵吗？收到！",
    "哒哒~ 收到双倍心动信号啦！",
    "好啦好啦听见啦，我在呢我在呢~",
    "双连击命中！奖励一个元气 wink~",
    "这么急着找我，是有什么好事嘛？",
    "收到！星星尾巴已高速摇摆~",
  ],
  stroke: [
    "呼噜呼噜…手法好舒服呀喵~",
    "顺毛真棒，耳朵要融化啦…",
    "唔嗯~ 再多梳两下头发嘛",
    "呼噜…今天也请继续这样宠我~",
    "好温柔的手势，尾巴尖都翘起来了",
    "顺毛能量充能中…心情值 UP！",
    "喵~ 头发亮晶晶的啦，谢谢主公~",
  ],
  drag: [
    "哇呀！被拎住后颈皮啦！",
    "悬空了悬空了，脚丫够不到地啦~",
    "带我去哪里呀？抓稳本喵哦！",
    "喵呜~ 正在进行高空星际迁徙！",
    "晃悠悠的…别突然松手吓我呀",
    "起飞啦~ 俯瞰桌面视野真好！",
  ],
  land: [
    "咚~ 完美肉垫着陆！",
    "安全落地~ 整理一下小裙摆",
    "哼哼，落地姿势可以打十分吧？",
    "着陆成功！刚刚差点飞太高啦",
    "哒~ 脚踏实地最安心了喵",
    "呼…安稳落脚，继续守着你~",
  ],
  dock_snap: [
    "贴边躲好啦~ 偷偷暗中观察中",
    "扒住屏幕边边，只露半个脑袋~",
    "切换到贴边潜伏模式，有事叫我哦",
    "靠边站好啦，绝不挡你视线喵~",
    "贴边待命！鼠标滑过来我就探头",
  ],
  dock_peek: [
    "探头！被你发现我在偷看啦~",
    "盯——工作辛苦啦，要喝口水吗？",
    "嘿咻，偷偷冒个泡打声招呼~",
    "探出半只耳朵听你说话喵~",
    "刷到我啦！要不要把我拉回中间玩？",
  ],
  feed_ok: [
    "啊呜~ 好好吃！幸福感拉满啦~",
    "嚼嚼嚼…主公投喂的最香了喵！",
    "能量条咻咻往上涨，谢谢投喂~",
    "美味！尾巴已经开心得转圈啦",
    "好吃到眯起眼睛~ 下次还想吃！",
  ],
  feed_stuffed: [
    "嗝~ 吃得圆滚滚啦，实在塞不下啦",
    "肚子已经鼓成小气球了喵…休息会儿",
    "超满足！先消化一下再吃下一顿吧",
    "呜哇好撑~ 再喂就要变成圆球猫啦",
  ],
  stroll_start: [
    "久坐不动脚会麻，去桌面溜达一圈~",
    "巡逻时间到！检查一下屏幕角落",
    "哒哒哒~ 散个小步活动活动筋骨",
    "去那边看看有没有掉落的星光碎片~",
    "本喵出巡一小会儿，马上回来~",
  ],
  stroll_bounce: [
    "哎呀咚！撞到屏幕边边啦~",
    "呜哇，差点一头扎进边框里！",
    "此路不通~ 优雅转身折返喵",
    "碰壁啦！换个方向继续散步~",
    "咚的一声，还好刘海缓冲了一下！",
  ],
};

const AMBIENT_LINES_BY_PERIOD: Record<DayPeriod, readonly string[]> = {
  morning: [
    "早安呀~ 伸个大懒腰开启元气一天！",
    "晨光洒在桌面上了，记得吃早饭哦喵",
    "早起的小猫有星光吃，今天也要顺利呀",
    "喝口温水醒醒神，本喵陪你一起加油~",
  ],
  afternoon: [
    "午后阳光暖洋洋的，眼皮有点想打架呢…",
    "忙了一阵子啦，抬头看看远处歇歇眼吧~",
    "下午茶时间到没？本喵已经准备好陪吃啦",
    "安静陪在你旁边发会儿呆也很开心喵~",
  ],
  evening: [
    "傍晚啦~ 今天也辛苦你了，记得吃晚饭哦",
    "华灯初上，桌面上的星光开始亮起来啦~",
    "晚风轻轻的，有什么想聊的随时点我呀",
    "收尾节奏稳稳的，本喵一直在这儿守着~",
  ],
  late_night: [
    "夜深啦…屏幕亮亮的，别熬太晚伤眼睛哦",
    "嘘~ 悄悄打个哈欠，记得早点休息喵",
    "星空都出来了，忙完这一段就去睡觉吧~",
    "深夜伴读小猫在线，困了就放我去打盹呀",
  ],
};

export function resolveDayPeriod(date: Date = new Date()): DayPeriod {
  const hour = date.getHours();
  if (hour >= 6 && hour < 11) {
    return "morning";
  }
  if (hour >= 11 && hour < 18) {
    return "afternoon";
  }
  if (hour >= 18 && hour < 23) {
    return "evening";
  }
  return "late_night";
}

/**
 * Computes per-character typewriter delay (ms): crisp 30-38ms for short quips,
 * progressively faster for longer LLM replies so reading never drags.
 */
export function computeTypewriterStepMs(charCount: number): number {
  if (charCount <= 18) {
    return 34;
  }
  if (charCount <= 36) {
    return 28;
  }
  return Math.max(12, Math.min(22, Math.round(1400 / Math.max(1, charCount))));
}

export class PetDialoguePicker {
  private readonly recentByPool = new Map<string, string[]>();
  private readonly historyLimit: number;
  private readonly rng: () => number;

  constructor(options: { historyLimit?: number; rng?: () => number } = {}) {
    this.historyLimit = Math.max(1, options.historyLimit ?? 3);
    this.rng = options.rng ?? Math.random;
  }

  pick(category: PetDialogueCategory, now: Date = new Date()): string {
    let poolKey: string = category;
    let pool: readonly string[];
    if (category === "ambient") {
      const period = resolveDayPeriod(now);
      poolKey = `ambient:${period}`;
      pool = AMBIENT_LINES_BY_PERIOD[period];
    } else {
      pool = SCENE_LINES[category];
    }

    if (pool.length === 0) {
      return "";
    }
    if (pool.length === 1) {
      return pool[0];
    }

    const recent = this.recentByPool.get(poolKey) ?? [];
    const candidates = pool.filter((line) => !recent.includes(line));
    const effective = candidates.length > 0 ? candidates : pool;
    const rawRand = this.rng();
    const clampedRand = Number.isFinite(rawRand)
      ? Math.max(0, Math.min(0.999999, rawRand))
      : 0;
    const chosen = effective[Math.floor(clampedRand * effective.length)] ?? effective[0];

    const maxKeep = Math.min(this.historyLimit, pool.length - 1);
    const nextRecent = [...recent, chosen].slice(-Math.max(1, maxKeep));
    this.recentByPool.set(poolKey, nextRecent);
    return chosen;
  }

  reset(): void {
    this.recentByPool.clear();
  }
}
