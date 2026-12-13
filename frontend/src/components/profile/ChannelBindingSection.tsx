/**
 * 渠道来源绑定（P4a, 2026-12-13）——**自愿**动作，默认不绑定。
 *
 * 为什么需要它：匿名首访只能归因到浏览器（anon_id），不能自动关联账号；
 * 只有用户主动点这个按钮，才把「本设备的首访渠道」写到自己的账号上。
 *
 * 边界（写死在文案里，避免过度承诺）：
 * - 只绑定渠道来源，不上传自选/持仓/对话/交割单；
 * - 一个设备只能绑定一个账号，已绑定他人会明确报错；
 * - 不绑定不影响任何功能，也不影响 Pro 权益。
 */
import { useState } from 'react'
import { Link2 } from 'lucide-react'
import { Button } from '@sida/base-ui/components/ui/button'
import { useToast } from '@sida/base-ui/components/ui/toast'
import { bindDevice } from '@/lib/telemetry'

export default function ChannelBindingSection() {
  const { toast } = useToast()
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState(false)

  async function onBind() {
    setBusy(true)
    try {
      const out = await bindDevice()
      if (out.ok) {
        setDone(true)
        toast('已把本设备的渠道来源绑定到当前账号（不影响任何数据）', 'success')
      } else {
        toast(out.message || '绑定失败', 'error')
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="analysis-section">
      <div className="mb-3 flex items-center gap-2">
        <Link2 className="h-4 w-4 text-primary" />
        <h3 className="text-[14px] font-semibold text-foreground">渠道来源（可选）</h3>
      </div>
      <p className="mb-3 text-[12px] leading-relaxed text-muted-foreground">
        我们只按浏览器匿名统计首访渠道（例如微信 / 搜索 / 直接访问），用于判断哪些入口真正有用。
        本设备目前是匿名身份；你可以自愿把它绑定到当前账号，让渠道归因更准确。
        绑定只包含渠道来源，不包含自选、持仓、对话或交割单；一个设备只能绑定一个账号。
      </p>
      {done ? (
        <div className="rounded-lg bg-s2 px-3 py-2 text-[12px] text-muted-foreground">
          已绑定：本设备的渠道来源已记到当前账号。之后换设备需要在新设备上重新绑定。
        </div>
      ) : (
        <Button variant="secondary" size="sm" className="h-8 text-[12px]" disabled={busy} onClick={() => void onBind()}>
          {busy ? '绑定中…' : '把本设备渠道来源绑定到我的账号'}
        </Button>
      )}
    </section>
  )
}
