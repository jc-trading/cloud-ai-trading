/**
 * P5 intraday reads; watch is admin-only.
 */
import client from './client'

export const getWatch = (session = null) => client.get('/intraday/watch', { params: session ? { session } : {} })

export const getEngine = () => client.get('/intraday/engine')

export const getGroupIntraday = (id, date = null) => client.get(`/intraday/groups/${id}`, { params: date ? { date } : {} })
