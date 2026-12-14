"""Fragment navigation shared by the Moments exporter and the legacy-page adapter."""

FOCUS_JS = r"""
function focusInteraction(card, h){
  if (!card) return;
  var selector = h[3] === 'l' ? '.lk' : '.cmt';
  var target = card.querySelectorAll(selector)[Number(h[4])] || card;
  target.style.scrollMarginTop = ((document.querySelector('header') || {}).offsetHeight || 100) + 8 + 'px';
  target.scrollIntoView({block:'center'});
  if (target.animate) target.animate([{outline:'3px solid #ffae35'}, {outline:'3px solid transparent'}], 2400);
}
var interactionHash = /^#sns-(\d{8})-(\d+)-([lc])(\d+)$/;
"""

LAZY_START = "  rebuild();\n  // 给页面/调试用"
LAZY_JUMP = FOCUS_JS + """
function jumpInteraction(){
  var h = interactionHash.exec(location.hash);
  if (!h) return false;
  var di = DAYS.findIndex(function(d){return d.key === h[1];});
  if (di < 0) return false;
  if (q) q.value = '';
  if (from) from.value = '';
  if (to) to.value = '';
  selected = null;
  if (showRevoked) showRevoked.checked = true;
  document.body.classList.add('show-revoked');
  var ready = rebuild(di);
  if (ready) ready.then(function(){
    var block = list.querySelector('[data-sns-day="' + h[1] + '"]');
    if (block) focusInteraction(block.querySelectorAll('.card')[Number(h[2])], h);
  });
  return true;
}
window.addEventListener('hashchange', jumpInteraction);
if (!jumpInteraction()) rebuild();
  // 给页面/调试用"""

STATIC_SCRIPT = "<script>(function(){" + FOCUS_JS + """
function jump(){
  var h = interactionHash.exec(location.hash);
  if (!h || window.WX_SNS_LAZY) return;
  var toggle = document.getElementById('showRevoked');
  if (toggle && !toggle.checked) toggle.click();
  var cards = document.querySelectorAll('.card[data-d="' + h[1] + '"]');
  focusInteraction(cards[Number(h[2])], h);
}
window.addEventListener('hashchange', jump);
jump();
})();</script>"""


def enable_moments_links(page):
    if "var interactionHash =" in page:
        return page
    if LAZY_START in page:
        return page.replace(LAZY_START, LAZY_JUMP, 1)
    return page.replace("</body>", STATIC_SCRIPT + "</body>", 1)
