import { useEffect, useRef, useState } from 'react'
import {
  Files, HardDrive, History, LayoutDashboard, LockKeyhole, MessageCircleQuestion,
  Network, ScanLine,
} from 'lucide-react'
import { Library, ReportHistory, ReportPage, LatestReview } from './Reports'
import { Preview } from './Workflow'

const tabs = [
  ['review', 'Review', LayoutDashboard],
  ['reports', 'Manual reports', Files],
  ['graph', 'Knowledge graph', Network],
  ['questions', 'Questions', MessageCircleQuestion],
  ['history', 'History', History],
] as const

export function App() {
  const [route, setRoute] = useState(location.hash)
  const lastReview = useRef('#review')
  const page = route.slice(1).split('/')[0]
  const [section, title] = tabs.find(([name]) => name === page) ?? tabs[0]
  const match = section === 'reports'
    ? /^#reports\/(\d+)(?:\/(\d+))?$/.exec(route)
    : /^#review\/(\d+)$/.exec(route)
  const reportId = match?.[1]

  useEffect(() => {
    function change() {
      setRoute(location.hash)
      window.scrollTo(0, 0)
    }
    window.addEventListener('hashchange', change)
    return () => window.removeEventListener('hashchange', change)
  }, [])

  useEffect(() => {
    document.title = 'iscan | ' + title
    if (reportId) lastReview.current = '#review/' + reportId
    else if (section === 'review') lastReview.current = '#review'
  }, [section, title, reportId])

  return <>
    <header><div className="topbar">
      <div className="brand"><ScanLine/>iscan</div>
      <nav aria-label="Workspace">
        {tabs.map(([id, name, Icon]) =>
          <button key={id} aria-current={section === id ? 'page' : undefined}
            onClick={() => {location.hash = id === 'review' ? lastReview.current : id}}>
            <Icon aria-hidden="true"/>{name}
            {(id === 'graph' || id === 'questions') && <LockKeyhole className="tabLock" aria-hidden="true"/>}
          </button>
        )}
      </nav>
      <div className="connection"><HardDrive/>Local</div>
    </div></header>
    {reportId && <ReportPage key={reportId} id={reportId}
      index={section === 'reports' ? Number(match?.[2] ?? 0) : undefined}/>}
    {!reportId && section === 'review' && <LatestReview/>}
    {!reportId && section === 'reports' && <Library/>}
    {section === 'history' && <ReportHistory/>}
    {(section === 'graph' || section === 'questions') &&
      <Preview title={title} graph={section === 'graph'}/>}
  </>
}
