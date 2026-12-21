"""
🎲 统一奖池「幸运随机空投」自动发奖入口（原创世域名签到分红已于 2026-12-21 停办并归集清零）

说明：
  GitHub Actions 定时任务（otc-refund-keeper.yml）每 5 分钟执行 `python -u gen_prize.py`，
  注入统一奖池钱包私钥 GEN_POOL_KEY（0xf1a8…a6c2）与 BACKUP_KEY，并自动持久化 data/gen_prize.json。
  本文件直接委托给 lucky_prize.main() 执行全新统一奖池的自动开奖推进与自动发奖。
"""
import lucky_prize


if __name__ == "__main__":
    lucky_prize.main()
