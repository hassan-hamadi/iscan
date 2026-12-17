import { useId, useState } from 'react'
import { ArrowRight, ArrowUpRight, Check, LockKeyhole } from 'lucide-react'
import './preview.css'

const explanation = 'This step is blurred until AI-assisted review is available.'

function LockedStep({title}: {title: string}) {
  const tip = useId()
  const [visible, setVisible] = useState(false)
  return <button className="step pending" aria-describedby={tip}
    onPointerEnter={event => {if (event.pointerType !== 'touch') setVisible(true)}}
    onPointerLeave={event => {if (event.pointerType !== 'touch') setVisible(false)}}
    onFocus={() => setVisible(true)} onBlur={() => setVisible(false)}
    onClick={() => setVisible(true)}
    onKeyDown={event => {if (event.key === 'Escape') setVisible(false)}}>
    <span className="blurredStep" aria-hidden="true"><i/><i/></span>
    <LockKeyhole aria-hidden="true"/>
    <strong>{title}</strong>
    <span role="tooltip" id={tip} hidden={!visible}>{explanation}</span>
  </button>
}

export function Workflow({source, hasSource}: {source: string, hasSource: boolean}) {
  return <div className="path">
    <a className="step complete" href={source}>
      <span className="marker"><Check/></span>
      <span><strong>Semgrep result</strong><small>{hasSource ? 'View source' : 'View details'}</small></span>
      <ArrowUpRight className="stepLink"/>
    </a>
    <LockedStep title="Evidence"/>
    <LockedStep title="Policy question"/>
    <LockedStep title="Assessment"/>
  </div>
}

export function Preview({title, graph}: {title: string, graph: boolean}) {
  return <main>
    <div className="heading"><h1>{title}</h1></div>
    <section className="preview">
      <div aria-hidden="true" className={graph ? 'previewGraph' : 'previewQuestions'}>
        <i/><i/><i/><i/><i/><i/>
      </div>
      <div className="previewMessage" role="status">
        <LockKeyhole/>
        <h2>AI review is in development</h2>
        <p>{graph ? 'The graph will show the sources and relationships behind a review.' : 'This is where AI will ask for missing policy details.'} You can review imported reports now.</p>
        <a className="secondary" href="#reports">Manual reports <ArrowRight/></a>
      </div>
    </section>
  </main>
}
