import { createContext, useContext } from 'react'
import type { IgnoreOverrides } from './readScope'

export interface Project {
  id: number
  name: string
  checkout_path: string | null
  profile_id: number | null
  model: string | null
  ignore_overrides: IgnoreOverrides
}

export const ProjectContext = createContext<Project | null>(null)

export function projectLink(id: number, page: string) {
  return (id === 1 ? '#' : '#projects/' + id + '/') + page
}

export function useProject() {
  const project = useContext(ProjectContext)!
  return {project, link: (page: string) => projectLink(project.id, page)}
}
