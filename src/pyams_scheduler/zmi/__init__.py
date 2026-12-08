#
# Copyright (c) 2015-2021 Thierry Florac <tflorac AT ulthar.net>
# All Rights Reserved.
#
# This software is subject to the provisions of the Zope Public License,
# Version 2.1 (ZPL).  A copy of the ZPL should accompany this distribution.
# THIS SOFTWARE IS PROVIDED "AS IS" AND ANY AND ALL EXPRESS OR IMPLIED
# WARRANTIES ARE DISCLAIMED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF TITLE, MERCHANTABILITY, AGAINST INFRINGEMENT, AND FITNESS
# FOR A PARTICULAR PURPOSE.
#

"""PyAMS_scheduler.zmi module

This module defines base tasks management views.
"""

import json
from itertools import chain

from pyramid.decorator import reify
from pyramid.httpexceptions import HTTPBadRequest, HTTPNotFound
from pyramid.location import lineage
from pyramid.view import view_config
from zope.container.interfaces import IOrderedContainer
from zope.interface import Interface, implementer
from zope.intid import IIntIds
from zope.lifecycleevent import ObjectMovedEvent

from myams_js.interfaces import IContentUIConfiguration, ITableColumnUIConfiguration
from pyams_layer.interfaces import IPyAMSLayer
from pyams_layer.skin import apply_skin
from pyams_pagelet.pagelet import pagelet_config
from pyams_scheduler.interfaces import IBaseTaskScheduling, IScheduler, ITask, MANAGE_TASKS_PERMISSION, TASKS_SCHEDULER_LABEL
from pyams_scheduler.interfaces.folder import ITaskContainer, ITaskFolder
from pyams_scheduler.interfaces.task.pipeline import IPipelineTask
from pyams_scheduler.zmi.interfaces import IPipelineTaskContainerTable, ITaskContainerTable, ITaskContainerView
from pyams_security.interfaces.base import VIEW_SYSTEM_PERMISSION
from pyams_table.column import GetAttrColumn
from pyams_table.interfaces import IColumn, IValues
from pyams_utils.adapter import ContextRequestViewAdapter, adapter_config
from pyams_utils.dict import camel_dict, merge_dict
from pyams_utils.factory import create_object, factory_config
from pyams_utils.interfaces import ICacheKeyValue, MISSING_INFO
from pyams_utils.interfaces.traversing import IPathElements
from pyams_utils.list import unique_iter
from pyams_utils.registry import get_utility
from pyams_utils.traversing import get_parent
from pyams_utils.url import absolute_url
from pyams_viewlet.manager import viewletmanager_config
from pyams_zmi.helper.container import delete_container_element
from pyams_zmi.helper.event import get_json_table_row_refresh_event
from pyams_zmi.interfaces import IAdminLayer
from pyams_zmi.interfaces.table import ITableElementEditor
from pyams_zmi.interfaces.viewlet import IMenuHeader, IPropertiesMenu, ISiteManagementMenu
from pyams_zmi.skin import AdminSkin
from pyams_zmi.table import ActionColumn, I18nColumnMixin, IconColumn, NameColumn, Table, TableAdminView, \
    TableElementEditor, TrashColumn
from pyams_zmi.ui.table import ColumnContentUIConfiguration, IconColumnUIConfiguration, \
    SortableTableContentUIConfiguration, \
    TableContentUIConfiguration, TrashColumnUIConfiguration, get_row_data
from pyams_zmi.utils import get_object_hint
from pyams_zmi.zmi.viewlet.menu import NavigationMenuItem

__docformat__ = 'restructuredtext'

from pyams_scheduler import _  # pylint: disable=ungrouped-imports


@adapter_config(required=(IScheduler, IAdminLayer, Interface, ISiteManagementMenu),
                provides=IMenuHeader)
def scheduler_menu_header(context, request, view, manager):  # pylint: disable=unused-argument
    """Scheduler menu header"""
    return TASKS_SCHEDULER_LABEL


@adapter_config(required=(IScheduler, IAdminLayer, Interface),
                provides=ITableElementEditor)
class SchedulerElementEditor(TableElementEditor):
    """Scheduler element editor"""

    view_name = 'admin'
    modal_target = False

    def __new__(cls, context, request, view):  # pylint: disable=unused-argument
        if not request.has_permission(VIEW_SYSTEM_PERMISSION, context=context):
            return None
        return TableElementEditor.__new__(cls)


#
# Task container view
#

def get_table_rows(table, parent, node):
    """Get table rows for node and its parents"""
    rows = []
    if ITaskContainer.providedBy(parent):
        for subnode in parent.values():
            row = table.setup_row(subnode)
            row_data = get_row_data(table, row)
            if subnode in lineage(node):
                row_data['__expanded'] = True
                row_data['__children'] = get_table_rows(table, subnode, node)
            rows.append(row_data)
    return rows


@viewletmanager_config(name='tasks-list.menu',
                       context=ITaskContainer, layer=IAdminLayer,
                       manager=ISiteManagementMenu, weight=10,
                       permission=VIEW_SYSTEM_PERMISSION,
                       provides=IPropertiesMenu)
class TaskContainerListMenu(NavigationMenuItem):
    """Task container list menu"""

    label = _("Tasks definition")
    icon_class = 'fa fa-clock'
    href = '#tasks-list.html'


@factory_config(ITaskContainerTable)
class TaskContainerTable(Table):
    """Scheduler tasks table"""

    sort_on = None
    can_sort = False
    display_if_empty = True

    @property
    def css_classes(self):
        classes = super().css_classes.copy()
        classes.update({
            'thead': 'droppable' if ITaskFolder.providedBy(self.context) else '',
            'tr': 'draggable'
        })
        return classes

    @reify
    def data_attributes(self):
        attributes = super().data_attributes
        attributes['table'].update({
            'data-ams-modules': 'container',
            'data-ams-drop-action': 'change-parent.json'
        })
        attributes.setdefault('thead', {}).update({
            'data-ams-droppable-classes': json.dumps({
                'ui-droppable-active': 'bg-secondary',
                'ui-droppable-hover': 'bg-light'
            }),
            'data-ams-droppable-drop': 'MyAMS.container.moveToGrandParent',
            'data-ams-drop-action': 'move-to-parent.json'
        })
        attributes.setdefault('tr', {}).update({
            'data-ams-draggable-axis': 'y',
            'data-ams-draggable-containment': '.table',
            'data-ams-draggable-delay': 50,
            'data-ams-draggable-revert': 'invalid',
            'data-ams-draggable-revert-duration': 250,
            'data-ams-droppable-classes': json.dumps({
                'ui-droppable-active': 'bg-secondary',
                'ui-droppable-hover': 'bg-light'
            }),
            'data-ams-droppable-drop': 'MyAMS.container.moveToNewParent'
        })
        return attributes

    def render_row(self, row, css_class=None):
        item, _col, _colspan = row[0]
        return super().render_row(row, css_class='droppable' if ITaskFolder.providedBy(item) else None)


@adapter_config(required=(ITaskContainer, IAdminLayer, ITaskContainerTable),
                provides=IValues)
class TaskContainerTableValues(ContextRequestViewAdapter):
    """Task container values adapter"""

    @property
    def values(self):
        """Scheduler tasks table values getter"""
        if IOrderedContainer.providedBy(self.context):
            yield from self.context.values()
        else:
            yield from sorted(self.context.values(),
                              key=lambda x: getattr(x, 'name') or x.__name__)


@adapter_config(required=(ITaskContainerTable, IAdminLayer),
                provides=IContentUIConfiguration)
class TaskContainerTableUIConfiguration(SortableTableContentUIConfiguration):
    """Task container table content UI configuration"""
    
    def to_ui_config(self, **kwargs):
        container = get_parent(self.table.context, ITaskContainer)
        can_drag = self.request.has_permission(MANAGE_TASKS_PERMISSION, context=container)
        if IOrderedContainer.providedBy(container):
            return super().to_ui_config(**kwargs)
        result = merge_dict({
            'props': {
                'tree': {
                    'fields': {
                        'api_id': '__nodeId',
                        'parent': '__parentId',
                        'has_children': '__hasChildren',
                        'expanded': '__expanded',
                        'children': '__children',
                        'draggable': '__draggable',
                        'accepts_children': '__acceptsChildren',
                        'accepts': '__accepts',
                        'node_type': '__nodeType'
                    },
                    'children_url': f"{{__location}}/get-task-nodes.json",
                    'children_method': 'GET',
                    'reload_on_expand': True,
                    'drag_drop': can_drag,
                    'move_url': absolute_url(container, self.request, 'move-task.json'),
                    'move_method': 'POST',
                    'draggable': can_drag,
                    'accepts_children': True,
                    'root_accepts': True,
                    'auto_expand_delay': 500,
                    'indent': '1.4rem',
                    'expand_all': {
                        'url': absolute_url(container, self.request, 'get-tasks-tree.json')
                    }
                }
            }
        }, super(SortableTableContentUIConfiguration, self).to_ui_config(**kwargs))
        try:
            index = result['props'].get('extensions', []).index('rowreorder')
        except ValueError:
            pass
        else:
            del result['props']['extensions'][index]
            del result['props']['options']['row_reorder']
            del result['props']['event_actions']['row_reorder']
        return result


@adapter_config(name='active',
                required=(ITaskContainer, IAdminLayer, ITaskContainerTable),
                provides=IColumn)
class TaskContainerActiveColumn(IconColumn):
    """Scheduler task active column"""

    def __new__(cls, context, request, table):
        if IPipelineTask.providedBy(context):
            return None
        return IconColumn.__new__(cls)
    
    weight = 1

    checker = ITask.providedBy

    def get_icon_hint(self, item):
        translate = self.request.localizer.translate
        schedule_mode = IBaseTaskScheduling(item, None) if ITask.providedBy(item) else None
        return translate(_("Enabled task")) if schedule_mode and schedule_mode.active \
            else translate(_("Disabled task"))

    def get_icon_class(self, item):
        schedule_mode = IBaseTaskScheduling(item, None) if ITask.providedBy(item) else None
        return 'far fa-reg-square-check' if schedule_mode and schedule_mode.active \
            else 'far fa-reg-square' if not IPipelineTask.providedBy(item.__parent__) \
            else None


@adapter_config(required=(TaskContainerActiveColumn, IAdminLayer),
                provides=ITableColumnUIConfiguration)
class TaskContainerActiveColumnUIConfiguration(IconColumnUIConfiguration):
    """Task container active column UI configuration"""

    def get_column_config(self, **kwargs):
        """Column configuration getter"""
        yield {
            'width': '24px',
            'actions': [
                {
                    'icon': f'{{__iconName::{self.context.id}}}',
                    'title': f'{{__iconHint::{self.context.id}}}',
                    'class_name': f'{{__className::{self.context.id}}}'
                }
            ]
        }

    def get_cell_content(self, item, colspan):
        schedule_mode = IBaseTaskScheduling(item, None) if ITask.providedBy(item) else None
        return merge_dict({
            f'__className::{self.context.id}':
                    'opacity-50' if schedule_mode and not schedule_mode.active else ''
        }, super().get_cell_content(item, colspan))
    

@adapter_config(name='icon',
                required=(ITaskContainer, IAdminLayer, ITaskContainerTable),
                provides=IColumn)
class TaskContainerIconColumn(IconColumn):
    """Task container icon column"""

    weight = 2

    def get_icon_hint(self, item):
        return get_object_hint(item, self.request, self.table)

    def get_icon_class(self, item):
        return getattr(item, 'icon_class', None)


@adapter_config(name='name',
                required=(ITaskContainer, IAdminLayer, ITaskContainerTable),
                provides=IColumn)
class TaskContainerNameColumn(NameColumn):
    """Task container name column"""


@adapter_config(required=(TaskContainerNameColumn, IAdminLayer),
                provides=ITableColumnUIConfiguration)
class TaskContainerNameColumnUIConfiguration(ColumnContentUIConfiguration):
    """Task container tree name column UI configuration"""
    
    def get_column_config(self, **kwargs):
        for result in super().get_column_config(**kwargs):
            yield merge_dict({
                'tree_toggle': True
            }, result)
    
    def get_cell_content(self, item, colspan):
        intids = get_utility(IIntIds)
        column = self.context
        css_class = column.table.get_css_class('tr.selected', item=item,
                                               render_class_attr=False)
        return merge_dict({
            self.context.id: self.context.get_value(item),
            '^DT_RowClass^': css_class,
            '__expanded': item in lineage(self.context.table.context),
            '__nodeId': intids.register(item),
            '__location': absolute_url(item, self.request),
            '__parentId': intids.register(item.__parent__),
            '__hasChildren': ITaskContainer.providedBy(item),
            '__acceptsChildren': ITaskContainer.providedBy(item),
        }, super().get_cell_content(item, colspan))


@adapter_config(name='id',
                required=(ITaskContainer, IAdminLayer, ITaskContainerTable),
                provides=IColumn)
class TaskContainerIdColumn(I18nColumnMixin, GetAttrColumn):
    """Task container ID column"""

    i18n_header = _("Task ID")
    attr_name = '__name__'
    weight = 20
    
    def get_value(self, obj):
        if ITaskContainer.providedBy(obj):
            translate = self.request.localizer.translate
            return translate(_("({} elements)")).format(len(obj))
        return super().get_value(obj)


@adapter_config(name='clone',
                required=(ITaskContainer, IAdminLayer, ITaskContainerTable),
                provides=IColumn)
class TaskContainerCloneColumn(ActionColumn):
    """Task container clone column"""

    folder_hint = _("Clone folder")
    task_hint = _("Clone task")

    icon_class = 'far fa-clone'

    def has_permission(self, item):
        return self.request.has_permission(MANAGE_TASKS_PERMISSION, context=item)

    def get_icon_hint(self, item):
        translate = self.request.localizer.translate
        if ITaskFolder.providedBy(item):
            return translate(self.folder_hint)
        return translate(self.task_hint)

    def get_url(self, item):
        href = 'clone-task.html' if ITask.providedBy(item) else 'clone-folder.html'
        return absolute_url(item, self.request, href)

    weight = 100


@adapter_config(name='trash',
                required=(ITaskContainer, IAdminLayer, ITaskContainerTable),
                provides=IColumn)
class TaskContainerTrashColumn(TrashColumn):
    """Task container trash column"""

    permission = MANAGE_TASKS_PERMISSION


@adapter_config(required=(TaskContainerTrashColumn, IAdminLayer),
                provides=ITableColumnUIConfiguration)
class TaskContainerTrashColumnUIConfiguration(TrashColumnUIConfiguration):
    """Task container trash column UI configuration"""

    def get_column_config(self, **kwargs):
        """Column configuration getter"""
        intids = get_utility(IIntIds)
        for result in super().get_column_config(**kwargs):
            result.get('actions')[0]['payload'].update({
                'context': hex(intids.queryId(self.context.table.context))[2:]
            })
            yield result


@view_config(name='delete-element.json',
             context=ITaskContainer,
             request_type=IPyAMSLayer, request_method='POST',
             permission=MANAGE_TASKS_PERMISSION,
             renderer='json')
def delete_container_task(request):
    """Delete scheduler task"""
    intids = get_utility(IIntIds)
    context = None
    context_id = request.get_param('context')
    if context_id:
        context = intids.queryObject(int(context_id, 16))
    return delete_container_element(request,
                                    container_factory=ITaskContainer,
                                    table_factory=IPipelineTaskContainerTable
                                            if IPipelineTask.providedBy(context) else ITaskContainerTable,
                                    parent=context)


@pagelet_config(name='tasks-list.html',
                context=ITaskContainer, layer=IPyAMSLayer,
                permission=VIEW_SYSTEM_PERMISSION)
@implementer(ITaskContainerView)
class TaskContainerView(TableAdminView):
    """Task container view"""

    title = _("Scheduler tasks")
    table_class = ITaskContainerTable
    table_label = _("List of scheduler tasks")

    @property
    def back_url(self):
        """Form back URL getter"""
        if IScheduler.providedBy(self.context):
            return '/admin#utilities.html'
        return absolute_url(self.context.__parent__, self.request, 'admin')

    back_url_target = None


@view_config(name='get-task-nodes.json',
             context=ITaskContainer,
             request_type=IPyAMSLayer,
             permission=VIEW_SYSTEM_PERMISSION,
             renderer='json')
def get_tree(request):
    """Get tasks tree"""
    apply_skin(request, AdminSkin)
    context = request.context
    table = create_object(ITaskContainerTable, context=context, request=request)
    table.update()
    result = []
    for item in context.values() if IOrderedContainer.providedBy(context) else sorted(context.values(), key=lambda x: x.name):
        row = table.setup_row(item)
        result.append(get_row_data(table, row))
    return camel_dict({
        'status': 'success',
        'rows': result
    })


@view_config(name='get-tasks-tree.json',
             context=ITaskContainer,
             request_type=IPyAMSLayer,
             permission=VIEW_SYSTEM_PERMISSION,
             renderer='json')
def get_tasks_tree(request):
    """Get tasks tree"""

    def get_tree_values(parent):
        """Iterator over container tree items"""
        for item in parent.values() if IOrderedContainer.providedBy(parent) \
                else sorted(parent.values(), key=lambda x: x.name):
            yield item
            if ITaskContainer.providedBy(item):
                yield from get_tree_values(item)

    apply_skin(request, AdminSkin)
    context = request.context
    table = create_object(ITaskContainerTable, context=context, request=request)
    table.update()
    result = []
    for item in get_tree_values(context):
        row = table.setup_row(item)
        result.append(get_row_data(table, row))
    return camel_dict({
        'status': 'success',
        'rows': result
    })


@view_config(name='move-task.json',
             context=ITaskContainer,
             request_type=IPyAMSLayer,
             permission=MANAGE_TASKS_PERMISSION,
             renderer='json')
def move_task(request):
    """Move task to another position"""
    apply_skin(request, AdminSkin)
    translate = request.localizer.translate
    intids = get_utility(IIntIds)
    # extract context ID and path
    context_id = intids.queryId(request.context)
    # extract request params
    node_id = request.get_param('nodeId', type=int, nullable=True)
    old_parent_id = request.get_param('oldParentId', type=int, nullable=True)
    new_parent_id = request.get_param('newParentId', type=int, nullable=True)
    index = request.get_param('index', type=int)
    # check parameters
    if not node_id:
        return {
            'status': 'error',
            '@myams.message': translate(_("Missing node ID parameter"))
        }
    node = intids.queryObject(node_id)
    if node is None:
        return {
            'status': 'error',
            '@myams.message': translate(_("Invalid node ID parameter"))
        }
    node_path = IPathElements(node)
    if context_id not in node_path.parents:
        return {
            'status': 'error',
            '@myams.message': translate(_("This node is not a child of the current context"))
        }
    old_parent = intids.queryObject(old_parent_id) if old_parent_id else request.context
    old_parent_path = IPathElements(old_parent)
    if context_id not in old_parent_path.parents:
        return {
            'status': 'error',
            '@myams.message': translate(_("Old parent is not a child of the current context"))
        }
    if old_parent_id and (old_parent_id not in node_path.parents):
        return {
            'status': 'error',
            '@myams.message': translate(_("Old parent is not a parent of the current node"))
        }
    new_parent = intids.queryObject(new_parent_id) if new_parent_id else request.context
    if not ITaskContainer.providedBy(new_parent):
        return {
            'status': 'error',
            '@myams.message': translate(_("New parent is not a site container"))
        }
    new_parent_path = IPathElements(new_parent)
    if context_id not in new_parent_path.parents:
        return {
            'status': 'error',
            '@myams.message': translate(_("New parent is not a child of the current context"))
        }
    if node_id in new_parent_path.parents:
        return {
            'status': 'error',
            '@myams.message': translate(_("Can't reparent object to one of it's children"))
        }
    # mode child to new parent
    if (node.__parent__ is old_parent) and (node.__parent__ is not new_parent):
        new_name = old_name = node.__name__
        if old_name in new_parent:
            idx = 1
            new_name = f'{old_name}-{idx:02}'
            while new_name in new_parent:
                idx += 1
                new_name = f'{old_name}-{idx:02}'
        new_parent[new_name] = node
        del old_parent[old_name]
        request.registry.notify(ObjectMovedEvent(node, old_parent, old_name, new_parent, new_name))
    # check new parent children order
    if IOrderedContainer.providedBy(new_parent):
        parent_keys = list(new_parent.keys())
        parent_keys.remove(node.__name__)
        parent_keys.insert(index, node.__name__)
        new_parent.updateOrder(parent_keys)
    return {
        'status': 'success',
        '@myams.events': [
            # the displayed tree table is the one of the request context: its ID
            # (which depends on its context) must be used, whatever the new parent
            get_json_table_row_refresh_event(request.context, request,
                                             ITaskContainerTable, node)
        ]
    }
