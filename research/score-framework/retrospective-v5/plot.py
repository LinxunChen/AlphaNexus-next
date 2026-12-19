"""Plot completed frozen evidence, without any data retrieval or fitting."""
import json
from datetime import date
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.font_manager import FontProperties
R=Path(__file__).resolve().parents[3];B=R/'data/local-artifacts/score-research/563020/retrospective-v21'
c=json.loads((B/'native-current-curves.json').read_text());a=json.loads((B/'native-current-audits.json').read_text())
font=FontProperties(fname='/System/Library/Fonts/STHeiti Light.ttc')
plt.rcParams.update({'axes.unicode_minus':False,'font.size':11})
fig,axes=plt.subplots(2,1,figsize=(14,8),sharex=True,constrained_layout=True)
for ax,mid,label,color in zip(axes,['F055','F067'],['年线反向＋股息率，两因子','年线反向＋股息率＋股债利差，三因子'],['#247d86','#b67b35'],strict=True):
 d=[date.fromisoformat(x) for x in c[mid]]
 ax.plot(d,list(c['AA0965'].values()),color='#a5adb5',alpha=.85,lw=1.1,label='X0599（线上原公式）')
 ax.plot(d,list(c[mid].values()),color=color,lw=2,label=mid+'（历史研究公式）')
 q=a[mid]['full']
 ax.set_title(f'{mid}｜{label}\n日变化≤1分 {q["fraction_le1_lower_bound"]*100:.2f}% · 最大 {q["max_move"]:.2f}分 · 0或10分占比 {q["endpoint_fraction"]*100:.2f}%',fontproperties=font,fontsize=12,loc='left',pad=10)
 ax.axhspan(0,.5,color='#eef0f3');ax.axhspan(9.5,10,color='#eef0f3')
 ax.set_ylim(-.1,10.2);ax.set_yticks([0,2,4,6,8,10]);ax.set_ylabel('价值分',fontproperties=font);ax.grid(alpha=.2)
 ax.legend(prop=font,loc='upper right',framealpha=.92)
 for sp in ['top','right']:ax.spines[sp].set_visible(False)
axes[-1].xaxis.set_major_locator(mdates.MonthLocator(interval=3));axes[-1].xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
fig.suptitle('回看早期简单模型：没有新增因子，也没有额外时间平滑\n563020严格原生431日，2025-01-02—2026-10-16；仅研究重建，线上未改',fontproperties=font,fontsize=15)
fig.savefig(B/'simple-score-comparison.png',dpi=150,bbox_inches='tight');fig.savefig(B/'simple-score-comparison.svg',bbox_inches='tight')
print('saved plot')
