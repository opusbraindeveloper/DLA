"""DASH assembly groups retain Period boundaries and exact visible intervals.

Staging writes original init/fragment bytes, not a final presentation. The caller
must apply each group's rational clipping/placement before final publication.
"""
from dataclasses import dataclass, replace

from .media_dash import DASHPlan, DASHPlanError
from .media_dash_fetch import DASHLoadedPlans
from .media_dash_store import layout
from .media_hls_assembly import stage_resource_sequence


@dataclass(frozen=True)
class DASHAssemblyGroup:
    plan: DASHPlan

    @property
    def presentation_start(self):return self.plan.segments[0].timing.presentation_start
    @property
    def presentation_end(self):return self.plan.segments[-1].timing.presentation_end
    @property
    def visible_start(self):return self.plan.segments[0].timing.visible_start
    @property
    def visible_end(self):return self.plan.segments[-1].timing.visible_end
    @property
    def trim_start(self):return self.visible_start-self.presentation_start
    @property
    def trim_end(self):return self.presentation_end-self.visible_end
    @property
    def requires_clipping(self):return self.trim_start!=0 or self.trim_end!=0


def split_dash_groups(plans):
    # Structural validation only: the sentinel hash is never persisted or used as source identity.
    plans=tuple(plans)
    layout(DASHLoadedPlans(plans,(),'0'*64))
    groups=[]
    for plan in plans:
        start=0
        for index in range(1,len(plan.segments)):
            previous,current=plan.segments[index-1:index+1]
            if (previous.initialization!=current.initialization
                    or previous.timing.presentation_end!=current.timing.presentation_start
                    or previous.timing.visible_end!=current.timing.visible_start):
                groups.append(DASHAssemblyGroup(replace(plan,segments=plan.segments[start:index])))
                start=index
        groups.append(DASHAssemblyGroup(replace(plan,segments=plan.segments[start:])))
    return tuple(groups)


def stage_dash_group(group, descriptors, output_fd, *, max_bytes, timeout=300,
                     cancel_event=None, output_links=1):
    if not isinstance(group,DASHAssemblyGroup):raise DASHPlanError('dash_assembly_invalid_group')
    checked=split_dash_groups((group.plan,))
    if len(checked)!=1 or checked[0]!=group:raise DASHPlanError('dash_assembly_invalid_group')
    segments=group.plan.segments
    sequence=([segments[0].initialization] if segments[0].initialization is not None else [])
    sequence += [segment.resource for segment in segments]
    return stage_resource_sequence(sequence,descriptors,output_fd,max_bytes=max_bytes,
        timeout=timeout,cancel_event=cancel_event,output_links=output_links,
        error=lambda code:DASHPlanError(code.replace('hls_','dash_',1)))
