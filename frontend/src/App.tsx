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
    ? /^#reports\/(\d+)(?:\/(result\/)?(\d+))?$/.exec(route)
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

  function handleDeleteReport(id: number) {
    if (lastReview.current === '#review/' + id) lastReview.current = '#review'
  }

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
      detail={section === 'reports'}
      legacyLink={!!match?.[3] && !match[2]}
      resultId={match?.[3] ? Number(match[3]) : undefined}/>}
    {!reportId && section === 'review' && <LatestReview/>}
    {!reportId && section === 'reports' && <Library onDeleted={handleDeleteReport}/>}
    {section === 'history' && <ReportHistory onDeleted={handleDeleteReport}/>}
    {(section === 'graph' || section === 'questions') &&
      <Preview title={title} graph={section === 'graph'}/>}
  </>
}
