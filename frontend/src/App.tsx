import { useEffect, useRef, useState } from 'react'
import {
  Files, FolderGit2, History, LayoutDashboard, MessageCircleQuestion,
  Network, ScanLine, Settings2,
} from 'lucide-react'
import { Library, ReportHistory, ReportPage, LatestReview } from './Reports'
import { KnowledgePage } from './Knowledge'
import { QuestionsPage } from './Questions'
import { ProjectContext, projectLink, useProject, type Project } from './projects'
import { request } from './api'
import { Settings, ProjectForm } from './Settings'

const tabs = [
  ['review', 'Review', LayoutDashboard],
  ['reports', 'Manual reports', Files],
  ['graph', 'Knowledge graph', Network],
  ['questions', 'Questions', MessageCircleQuestion],
  ['history', 'History', History],
  ['settings', 'Settings', Settings2],
] as const

export function App() {
  const [hash, setHash] = useState(location.hash)
  const [projects, setProjects] = useState<Project[]>()
  const [error, setError] = useState('')
  useEffect(() => {
    function change() {
      setHash(location.hash)
      window.scrollTo(0, 0)
    }
    window.addEventListener('hashchange', change)
    request<Project[]>('projects').then(setProjects).catch(() => setError('Could not load projects. Reload to try again.'))
    return () => window.removeEventListener('hashchange', change)
  }, [])

  const scoped = /^#projects\/(\d+)\/(.*)$/.exec(hash)
  const projectId = Number(scoped?.[1] ?? 1)
  const project = projects?.find(item => item.id === projectId)
  const route = scoped?.[2] ?? hash.slice(1)

  function update(saved: Project) {
    setProjects((list = []) => list.some(item => item.id === saved.id)
      ? list.map(item => item.id === saved.id ? saved : item)
      : [...list, saved])
  }

  if (!projects) return <main><p role={error ? 'alert' : 'status'}>{error || 'Loading projects…'}</p></main>
  if (!project) return <main className="reports"><p>Project unavailable.</p><a href="#review">Back to Review</a></main>
  return <ProjectContext.Provider key={project.id} value={project}>
    <Workspace projects={projects} route={route} onSaved={update}/>
  </ProjectContext.Provider>
}

function Workspace({projects, route, onSaved}: {projects: Project[], route: string, onSaved: (p: Project) => void}) {
  const {project, link} = useProject()
  const lastReview = useRef('review')
  const page = route.split('/')[0]
  const [section, title] = tabs.find(([name]) => name === (page === 'new' ? 'settings' : page)) ?? tabs[0]
  const match = section === 'reports'
    ? /^reports\/(\d+)(?:\/(result\/)?(\d+)(\/(?:evidence|assessment))?)?$/.exec(route)
    : /^review\/(\d+)$/.exec(route)
  const reportId = match?.[1]
  const focusSection = match?.[4] === '/evidence' ? 'evidence' : match?.[4] === '/assessment' ? 'assessment' : undefined
  const graphMatch = section === 'graph' ? /^graph\/(\d+)$/.exec(route) : null
  const questionMatch = section === 'questions' ? /^questions\/(\d+)$/.exec(route) : null

  useEffect(() => {
    document.title = project.name + ' | ' + title + ' | iscan'
    if (reportId) lastReview.current = 'review/' + reportId
    else if (section === 'review') lastReview.current = 'review'
  }, [section, title, reportId, project.name])

  function handleDeleteReport(id: number) {
    if (lastReview.current === 'review/' + id) lastReview.current = 'review'
  }

  return <>
    <header><div className="topbar">
      <div className="brand"><ScanLine/>iscan</div>
      <label className="projectPicker">
        <FolderGit2 aria-hidden="true"/>
        <select aria-label="Active project" title={project.name} value={project.id} onChange={event => {
          const value = event.target.value
          location.hash = value === 'new' ? link('new') : projectLink(Number(value), section)
        }}>
          {projects.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          <option value="new">+ New project</option>
        </select>
      </label>
      <nav aria-label="Workspace">
        {tabs.map(([id, name, Icon]) =>
          <button key={id} aria-current={section === id ? 'page' : undefined}
            onClick={() => {location.hash = link(id === 'review' ? lastReview.current : id)}}>
            <Icon aria-hidden="true"/>{name}
          </button>
        )}
      </nav>
    </div></header>
    {reportId && <ReportPage key={reportId} id={reportId}
      detail={section === 'reports'}
      focusSection={focusSection}
      legacyLink={!!match?.[3] && !match[2]}
      resultId={match?.[3] ? Number(match[3]) : undefined}/>}
    {!reportId && section === 'review' && <LatestReview/>}
    {!reportId && section === 'reports' && <Library onDeleted={handleDeleteReport}/>}
    {section === 'history' && <ReportHistory onDeleted={handleDeleteReport}/>}
    {section === 'settings' && (page === 'new'
      ? <main className="reports newProject"><div className="heading"><h1>New project</h1></div>
          <ProjectForm create onSaved={onSaved}/></main>
      : <Settings onSaved={onSaved}/>)}
    {section === 'graph' && <KnowledgePage entryId={graphMatch ? Number(graphMatch[1]) : undefined}/>}
    {section === 'questions' && <QuestionsPage questionId={questionMatch ? Number(questionMatch[1]) : undefined}/>}
  </>
}
