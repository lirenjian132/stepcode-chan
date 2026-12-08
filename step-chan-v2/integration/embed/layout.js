/* StepCode 娘 · 接入 StepCode 时的布局公式（纯函数，浏览器和 Node 里都能用，单元测试在 integration/tests/ 下）
   背景：StepCode 的主区是一张圆角卡片，里面的对话列原本 720 宽居中，两侧空白只有 80～90。
   角色要站得下，对话列必须让位：对话列左靠、变窄，右边空出一条给角色；窗口越宽，对话列越接近原来的宽度。 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.StepChanLayout = factory();
})(typeof self !== "undefined" ? self : this, function () {
  // 对话列最窄多少、最多多宽（上限由宿主界面自己的 --composer-width 决定，默认 720）
  const CHAT_MIN = 440;
  const CHAT_MAX = 720;
  // 对话列离卡片左缘、角色离对话列、角色离卡片右缘各留多少
  const GAP_LEFT = 32;
  const GAP_MID = 10;
  const GAP_RIGHT = 8;
  // 角色画面框的高度占窗口高度的上限（和独立原型一致）；窄到这个高度以下就不放角色，只留背景。
  // 「画面框」是素材那一整幅，比人物大一圈（人物的脚底下、头顶上都有留白）；人物高度由 board.js 按素材元数据从它反推
  const FIG_VH = 0.88;
  const FIG_MIN_H = 300;

  // 返回 { show, figH, figW, chatW }：figH / figW 是角色画面框的高和宽（像素），chatW 是对话列的宽；
  // show 为 false 时放不下角色（figH、figW 为 0，chatW 为 null），对话列照原来的样子
  function compute(mainW, winH, frameAspect, options) {
    const opt = options || {};
    const chatMin = opt.chatMin == null ? CHAT_MIN : opt.chatMin;
    const chatMax = opt.chatMax == null ? CHAT_MAX : opt.chatMax;
    const gapLeft = opt.gapLeft == null ? GAP_LEFT : opt.gapLeft;
    const gapMid = opt.gapMid == null ? GAP_MID : opt.gapMid;
    const gapRight = opt.gapRight == null ? GAP_RIGHT : opt.gapRight;
    const figVh = opt.figVh == null ? FIG_VH : opt.figVh;
    const figMinH = opt.figMinH == null ? FIG_MIN_H : opt.figMinH;
    if (!(mainW > 0) || !(winH > 0) || !(frameAspect > 0)) return { show: false, figH: 0, figW: 0, chatW: null };
    // 先按「对话列收到最窄」算角色最多能有多高：受窗口高度和右边剩余宽度两个上限约束
    const roomForFigure = mainW - chatMin - gapLeft - gapMid - gapRight;
    const figH = Math.min(figVh * winH, roomForFigure / frameAspect);
    if (figH < figMinH) return { show: false, figH: 0, figW: 0, chatW: null };
    const figW = figH * frameAspect;
    // 角色定下来之后，对话列拿走剩下的宽度，但不超过它原本的上限
    const chatW = Math.round(Math.min(chatMax, Math.max(chatMin, mainW - gapLeft - figW - gapMid - gapRight)));
    return { show: true, figH: Math.round(figH), figW: Math.round(figW), chatW };
  }

  return { compute, CHAT_MIN, CHAT_MAX, GAP_LEFT, GAP_MID, GAP_RIGHT, FIG_VH, FIG_MIN_H };
});
