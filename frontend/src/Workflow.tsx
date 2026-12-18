import {
  AlertCircle, AlertTriangle, ArrowUpRight, Check, CheckCircle2,
  Clock3, FileText, HelpCircle, MessageCircleQuestion, PauseCircle, ShieldCheck,
} from 'lucide-react'
import { useProject } from './projects'
import type { Counts } from './Evidence'
import type { ReviewSummary } from './Assessment'

function questionPresentation(review?: ReviewSummary) {
  if (review?.question_id && review.question_status === 'open') {
    return {Icon: HelpCircle, label: 'Answer question', cls: 'open_question', target: 'questions/' + review.question_id}
  }
  if (review?.question_id && review.question_status === 'answered') {
    return {Icon: CheckCircle2, label: 'Policy confirmed', cls: 'matches_policy', target: 'questions/' + review.question_id}
  }
  return {Icon: MessageCircleQuestion, label: 'Questions', cls: '', target: 'questions'}
}

function assessmentPresentation(review?: ReviewSummary) {
  if (!review) {
    return {Icon: ShieldCheck, label: 'Run AI review', cls: ''}
  }
  if (review.state === 'queued' || review.state === 'running') {
    return {Icon: Clock3, label: review.state === 'queued' ? 'Queued' : 'Reviewing…', cls: ''}
  }
  if (review.state === 'failed') {
    return {Icon: AlertCircle, label: 'Review failed', cls: 'failed'}
  }
  if (review.state === 'paused') {
    return {Icon: PauseCircle, label: 'Paused (limit)', cls: 'open_question'}
  }
  if (review.needs_recheck) {
    return {Icon: AlertTriangle, label: 'Needs recheck', cls: 'open_question'}
  }
  if (review.final_outcome === 'matches_policy') {
    return {Icon: CheckCircle2, label: 'Matches policy', cls: 'matches_policy'}
  }
  if (review.final_outcome === 'conflicts_with_policy') {
    return {Icon: AlertTriangle, label: 'Conflicts', cls: 'conflicts_with_policy'}
  }
  const suffix = review.unread_layers > 0 ? ` (${review.unread_layers} unread)` : ''
  return {Icon: HelpCircle, label: 'Open question' + suffix, cls: 'open_question'}
}

export function Workflow({
  source, hasSource, counts, review,
}: {
  source: string
  hasSource: boolean
  counts?: Counts
  review?: ReviewSummary
}) {
  const {link} = useProject()
  const Icon = counts?.pending ? Clock3 : counts?.attention ? AlertCircle : FileText
  const label = !counts ? 'Add source' : counts.pending ? 'Checking…' : counts.attention
    ? counts.attention + ' to review' : counts.total + (counts.total === 1 ? ' quote found' : ' quotes found')
  const question = questionPresentation(review)
  const QuestionIcon = question.Icon
  const assessment = assessmentPresentation(review)
  const AssessmentIcon = assessment.Icon
  return <div className="path">
    <a className="step complete" href={source}>
      <span className="marker"><Check/></span>
      <span><strong>Semgrep result</strong><small>{hasSource ? 'View source' : 'View details'}</small></span>
      <ArrowUpRight className="stepLink"/>
    </a>
    <a className="step evidenceStep" href={source + '/evidence'}>
      <Icon className={counts?.attention ? 'needsReview' : ''}/>
      <span><strong>Evidence</strong><small>{label}</small></span>
      <ArrowUpRight className="stepLink"/>
    </a>
    <a className={'step assessmentStep' + (question.cls ? ' ' + question.cls : '')} href={link(question.target)}>
      <QuestionIcon/>
      <span><strong>Policy question</strong><small>{question.label}</small></span>
      <ArrowUpRight className="stepLink"/>
    </a>
    <a className={'step assessmentStep' + (assessment.cls ? ' ' + assessment.cls : '')} href={source + '/assessment'}>
      <AssessmentIcon/>
      <span><strong>Assessment</strong><small>{assessment.label}</small></span>
      <ArrowUpRight className="stepLink"/>
    </a>
  </div>
}
