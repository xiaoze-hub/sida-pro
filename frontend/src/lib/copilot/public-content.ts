/** 旧消息和步骤摘要可能把诊断字段当成可读文本保存。拦在显示、title 与复制之前。 */
const DIAGNOSTIC = /(?:trace|request)[\s_-]*id\b|upstream[_ -]?(?:error|request|response)|\b(?:BadRequestError|APIStatusError|InternalServerError|Traceback)\b|\bHTTP(?:\/\d(?:\.\d)?)?\s+[45]\d{2}\b|\b(?:api[_ -]?key|authorization)\s*[:=]/i

export function publicDetail(text: unknown): string {
  return typeof text === 'string' && !DIAGNOSTIC.test(text) ? text : ''
}

export function publicMatchedClaims(raw: unknown): string[] {
  const claims: string[] = []
  if (!Array.isArray(raw)) return claims
  for (const item of raw) {
    const label = publicDetail(item).trim()
    if (label && !claims.includes(label)) claims.push(label)
    if (claims.length === 8) break
  }
  return claims
}

/** 兼容早期已保存的上游异常，避免展示或复制内部标识。 */
export function publicAssistantContent(text: string): string {
  if (DIAGNOSTIC.test(text) || /^\s*(?:抱歉，)?AI 服务暂时不可用[：:]/.test(text)) {
    return '抱歉，AI 服务暂时不可用，请稍后重试。'
  }
  return text
}

/** 公开错误只使用固定文案；异常可能含上游地址、请求标识或敏感参数。 */
export function publicResearchError(error: unknown): string {
  const text = typeof error === 'string' ? error : error instanceof Error ? error.message : ''
  if (/回答生成中断|stream_interrupted/.test(text)) return '回答生成中断，已收到的内容仅供参考。请查看过程后重试。'
  if (/未收到服务端终稿/.test(text)) {
    return '未收到服务端终稿，回答可能不完整。请先查看本轮过程，再决定是否重新提问。'
  }
  return '本次分析未能完成，请检查网络并查看本轮过程；确认状态后可重新提问。'
}

