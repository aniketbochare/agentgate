import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch
IN, OUT = 338.4, 70.5   # B tokens / month (47M conv x 6 turns x 1200 / 250)
def cost(pi, po): return IN*pi + OUT*po   # $K / month
grok, claude, gem = cost(3,15), cost(1,5), cost(0.30,2.50)
neb = cost(0.13,0.40)
ladder_free = 0.2*gem + 0.1*claude
ladder_paid = 0.7*neb + ladder_free
rows = [("All Grok 4", grok, "single"), ("All Claude Haiku 4.5", claude, "single"),
        ("All Gemini 3.8 Flash", gem, "single"),
        ("Ladder · 70% paid open-weight (Nebius rate)", ladder_paid, "ladder"),
        ("Ladder · 70% on a free tier (optimistic)", ladder_free, "ladder")]
for r in rows: print(f"{r[0]:45s} ${r[1]:,.1f}K")
col = {"single":"#C47F17","ladder":"#0E8A74"}
fig, ax = plt.subplots(figsize=(10,4.2), dpi=220)
ys = list(range(len(rows)))[::-1]
for y,(lab,v,k) in zip(ys,rows):
    ax.barh(y, v, height=0.55, color=col[k], edgecolor="white", linewidth=2)
    ax.text(v+25, y, f"${v/1000:.2f}M" if v>=1000 else f"${v:,.0f}K", va="center", fontsize=11, color="#1B3A5C", fontweight="bold")
ax.set_yticks(ys); ax.set_yticklabels([r[0] for r in rows], fontsize=11, color="#1B3A5C")
ax.set_xlim(0, 2450); ax.xaxis.set_visible(False)
for s in ["top","right","bottom"]: ax.spines[s].set_visible(False)
ax.spines["left"].set_color("#B8C7D6")
ax.tick_params(axis="y", length=0)
from matplotlib.patches import Patch
ax.legend(handles=[Patch(color=col["single"],label="Single-model route"),Patch(color=col["ladder"],label="Cost-ladder mix (70/20/10)")],
          loc="lower right", frameon=False, fontsize=10)
fig.suptitle("Monthly model spend at 47M conversations/month (≈338B input + 70B output tokens)", x=0.01, ha="left", fontsize=13, color="#1B3A5C", fontweight="bold")
fig.text(0.01, 0.01, "Prices: repo estimate table, $ per 1M tokens in/out. No free tier is sized for this volume, so the paid open-weight row is the planning number.", fontsize=8.5, color="#5A6E82")
plt.tight_layout(rect=(0,0.04,1,0.95))
plt.savefig("/home/claude/src/fig/12_cost.png", facecolor="white")
