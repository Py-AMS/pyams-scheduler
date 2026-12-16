#
# Copyright (c) 2015-2026 Thierry Florac <tflorac AT ulthar.net>
# All Rights Reserved.
#
# This software is subject to the provisions of the Zope Public License,
# Version 2.1 (ZPL).  A copy of the ZPL should accompany this distribution.
# THIS SOFTWARE IS PROVIDED "AS IS" AND ANY AND ALL EXPRESS OR IMPLIED
# WARRANTIES ARE DISCLAIMED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF TITLE, MERCHANTABILITY, AGAINST INFRINGEMENT, AND FITNESS
# FOR A PARTICULAR PURPOSE.
#

"""PyAMS xxx module


"""

import logging
import threading

from transaction.interfaces import ITransactionManager

from pyams_layer.skin import apply_skin
from pyams_scheduler.interfaces import IScheduler
from pyams_scheduler.interfaces.task import TASK_STATUS_ERROR, TASK_STATUS_OK
from pyams_scheduler.task import Task
from pyams_utils.dict import camel_dict
from pyams_utils.factory import create_object
from pyams_utils.interfaces.progress import ERROR_END_STATUS, FINISHED_PROGRESS_STATUS, RUNNING_PROGRESS_STATUS, \
    SUCCESS_END_STATUS
from pyams_utils.progress import get_progress_id, init_progress_status, set_progress_status
from pyams_utils.registry import query_utility
from pyams_utils.request import check_request
from pyams_utils.text import text_to_html
from pyams_zmi.skin import AdminSkin

__docformat__ = 'restructuredtext'

from pyams_scheduler import _


LOGGER = logging.getLogger('PyAMS (harvester)')

PROGRESS_HEARTBEAT_DELAY = 30
"""Delay, in seconds, between two refreshes of a running task progress status"""


#
# Background tasks helpers
#

def start_progress_task(context, request, task_factory, key, label, **kwargs):
    """Create and launch a new background task

    :return: progress ID, or None if scheduler utility is not available
    """
    scheduler = query_utility(IScheduler)
    if scheduler is None:
        return None
    progress_id = f'{key}::{get_progress_id()}'
    task = create_object(task_factory,
                         context=context,
                         principal_id=request.principal.id,
                         progress_id=progress_id,
                         base_url=request.application_url,
                         **kwargs)
    if task is None:
        return None
    init_progress_status(progress_id,
                         owner=request.principal.title,
                         label=label)
    task.name = label
    scheduler[progress_id] = task
    task.launch()
    return progress_id


def get_progress_track_event(progress_id):
    """Get JSON event used to track progress of a background task"""
    return camel_dict({
        'type': 'progress:track',
        'payload': {
            'progress_id': progress_id
        }
    })


#
# Task output helpers
#

def get_output_target_id(view):
    """Get ID of form output target"""
    return f'{view.id}-output-target'


def get_target_output_event(target_id, output, renderer='markdown'):
    """Get JSON event used to display output into given target"""
    return {
        'type': 'content:reload',
        'payload': {
            'target_id': target_id,
            'content': [{
                'component': 'ui.html',
                'props': {
                    'html': text_to_html(output or '-- NO OUTPUT --', renderer)
                }
            }]
        }
    }


def get_output_event(view, output, renderer='markdown'):
    """Get JSON event used to display form output"""
    return get_target_output_event(get_output_target_id(view), output, renderer)


def get_output_response(view, message, output, renderer='markdown', keep_modal_open=False):
    """Get JSON response used to display form output"""
    result = {
        'status': 'success',
        'keep_modal_open': keep_modal_open,
        '@myams.message': message
    }
    if output:
        result['@myams.events'] = [
            get_output_event(view, output, renderer)
        ]
    return camel_dict(result)


def get_task_started_response(view, progress_id, output=None):
    """Get JSON response sent when a background task is started"""
    translate = view.request.localizer.translate
    result = get_output_response(view,
                                 translate(_("Operation started in a background task")),
                                 output)
    result.setdefault('@myams.events', []).append(get_progress_track_event(progress_id))
    return result


class ProgressStatusUpdater:
    """Running task progress status updater

    Progress status is stored in a cache region whose values expire (default region);
    while the operation is running, the last known status is therefore stored again
    periodically by a background thread, so that it doesn't expire when the operation
    doesn't report its progress for a long time.

    The updater can be used as a context manager, which starts and stops this thread.
    """

    def __init__(self, progress_id, delay=PROGRESS_HEARTBEAT_DELAY):
        self.progress_id = progress_id
        self.delay = delay
        self.status = {}
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = None

    def __call__(self, message=None, length=None, current=None):
        """Update progress status"""
        with self.lock:
            self.status = {
                'message': message,
                'length': length,
                'current': current
            }
            self.store()

    def store(self):
        """Store last known progress status"""
        try:
            set_progress_status(self.progress_id, RUNNING_PROGRESS_STATUS, **self.status)
        except Exception:  # pylint: disable=broad-except
            LOGGER.exception("Can't update progress status of task %s", self.progress_id)

    def run(self):
        """Heartbeat thread target"""
        while not self.stopped.wait(self.delay):
            with self.lock:
                if self.stopped.is_set():
                    break
                self.store()

    def __enter__(self):
        self.thread = threading.Thread(target=self.run, daemon=True,
                                       name=f'progress-{self.progress_id}')
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        with self.lock:
            self.stopped.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None
        return False


class BaseProgressTask(Task):
    """Base task class with progress handler

    This class can be used to handle any long-running task manually started by a user
    for which a progress indicator is welcome.
    """

    def __init__(self, context, principal_id, progress_id, base_url, output_target_id=None):
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        super().__init__()
        self.target = context
        self.principal_id = principal_id
        self.progress_id = progress_id
        self.base_url = base_url
        self.output_target_id = output_target_id

    start_label = _("Starting operation...")
    error_label = _("Operation error:")
    completed_label = _("Operation completed.")
    failed_label = _("Operation failed!")

    def run(self, report, **kwargs):  # pylint: disable=unused-argument
        """Task run method"""
        request = check_request(principal_id=self.principal_id,
                                base_url=self.base_url)
        translate = request.localizer.translate
        context = self.target
        success = False
        output = None
        try:
            commit = ITransactionManager(self).commit
        except TypeError:  # task not stored in ZODB
            commit = None
        try:
            with ProgressStatusUpdater(self.progress_id) as progress:
                progress(translate(self.start_label))
                success, output = self.run_operation(context, request, progress, commit)
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.exception("Error in background task %s", self.name)
            output = "**{}** {}".format(translate(self.error_label), exc)
        finally:
            self.target = None
            if self.__parent__ is not None:
                del self.__parent__[self.__name__]
            report.write(output or '')
            events = []
            try:
                apply_skin(request, AdminSkin)
                if self.output_target_id:
                    events.append(get_target_output_event(self.output_target_id, output))
                events.extend(self.get_events(context, request))
            except Exception:  # pylint: disable=broad-except
                LOGGER.exception("Can't get background task events")
            set_progress_status(self.progress_id,
                                FINISHED_PROGRESS_STATUS,
                                end_status=SUCCESS_END_STATUS if success
                                    else ERROR_END_STATUS,
                                message=translate(self.completed_label) if success
                                    else translate(self.failed_label),
                                events=events,
                                notify=self.notify_on_finish)
        return (TASK_STATUS_OK if success else TASK_STATUS_ERROR), None

    def run_operation(self, context, request, progress, commit=None):
        """Run task operation

        :param progress: callable used to update progress status, with optional
            message, length and current arguments
        :return: tuple containing a success boolean flag and markdown output
        """
        raise NotImplementedError

    def get_events(self, context, request):  # pylint: disable=unused-argument
        """Get events sent to client browser when task is finished"""
        return []
