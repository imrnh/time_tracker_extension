import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';

import {
    earlierDefault,
    epochFromLocalFields,
    isFutureEpoch,
    splitLocalEpoch,
} from '../datetime.js';
import {
    formatClock,
    formatDateYMD,
    formatDuration,
    formatTimeRange,
} from '../format.js';
import {
    button,
    clearChildren,
    createDropdownButton,
    divider,
    ellipsize,
    entryField,
    hbox,
    icon,
    iconButton,
    label,
    makeScroll,
    setEnabled,
    setFieldInvalid,
    showMessage,
    spacer,
    vbox,
    wrapLabel,
} from '../widgets.js';

const NOTE_PROJECTS = 'To create or edit projects, go to Projects.';
const NOTE_TYPES = 'To create or edit task types, go to Projects.';

function formatError(res, fallback) {
    return res && typeof res.error === 'string' && res.error ? res.error : fallback;
}

export class TimerPage {
    constructor(ctx) {
        this.ctx = ctx;
        this.root = vbox('tt-page tt-timer-page', [], {
            x_expand: true,
            y_expand: true,
        });

        this._destroyed = false;
        this._snapshot = null;
        this._projects = [];
        this._projectId = '';
        this._typeId = '';
        this._active = null;
        this._startMode = 'now';
        this._validStart = false;
        this._startTs = 0;
        this._startBusy = false;
        this._stopBusy = false;
        this._loadSeq = 0;
        this._editToken = 0;
        this._deleteToken = 0;
        // History follows the start form's project until All projects is
        // explicitly selected. '' is the all-projects filter value.
        this._historyProjectId = '';
        this._historyFollowProject = true;
        // Timer-mode countdown state. Default mode is time_tracker.
        this._mode = 'time_tracker';
        this._countdown = null;
        this._countdownBusy = false;
        this._cancelCountdownBusy = false;

        this._buildForm();
        this._buildRunningArea();
        this._buildEntriesPanel();
        this._buildCountdownArea();

        this._historyDivider = divider('tt-divider tt-timer-history-divider');
        this.entriesTitleRow.add_style_class_name('tt-timer-history-title');
        this.root.add_child(this.formBox);
        this.root.add_child(this.runningArea);
        this.root.add_child(this.countdownArea);
        this.root.add_child(this._historyDivider);
        this.root.add_child(this.entriesTitleRow);
        this.root.add_child(this.entriesPanel);

        this.runningArea.hide();
        this.customBox.hide();
        this.formError.hide();
        this.runningError.hide();
        this.countdownSetupBox.hide();
        this.countdownRunningBox.hide();
        this.countdownError.hide();
        this.countdownRunningError.hide();

        this._updateDropdowns();
        this._updateHistoryDropdown();
        this._updateStartState();
        this._renderEntries(null, 'loading');
        this._updateMode();
    }

    _buildForm() {
        this.taskEntry = entryField({
            hint: 'Task name',
            accessibleName: 'Task name',
            onChanged: () => this._onFormChanged(),
            onActivate: () => {
                if (this._validStart)
                    this._onStartClicked();
            },
        });

        this.projectDd = createDropdownButton({
            accessibleName: 'Project',
            onClick: anchor => this._openProjectDropdown(anchor),
        });
        this.typeDd = createDropdownButton({
            accessibleName: 'Task type',
            onClick: anchor => this._openTypeDropdown(anchor),
        });

        this.startFromDd = createDropdownButton({
            accessibleName: 'Start from',
            onClick: anchor => this._openStartFromDropdown(anchor),
        });
        this.startFromDd.setText('Start from: Now');
        this.startFromDd.button.x_expand = true;
        this.startFromDd.button.add_style_class_name('tt-startfrom-btn');

        this.startHint = label('', 'tt-hint', {
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        ellipsize(this.startHint);

        this.startIcon = icon('media-playback-start-symbolic', {
            size: 18,
            styleClass: 'tt-icon tt-icon-light',
        });
        this.startIcon.x_align = Clutter.ActorAlign.CENTER;

        this.startBtn = new St.Button({
            style_class: 'tt-start-btn',
            can_focus: true,
            reactive: true,
            width: 44,
            height: 44,
            y_align: Clutter.ActorAlign.CENTER,
            child: this.startIcon,
            accessible_name: 'Start',
        });
        this.startBtn.connect('clicked', () => this._onStartClicked());

        // First row: task name with the round Start button beside it.
        const taskRow = hbox(
            'tt-row tt-timer-task-row',
            [this.taskEntry, this.startBtn],
            {x_expand: true}
        );

        // Second row: Project, Task Type, and Start from share one row.
        const controlsRow = hbox(
            'tt-row tt-timer-controls-row',
            [
                this.projectDd.button,
                this.typeDd.button,
                this.startFromDd.button,
            ],
            {x_expand: true}
        );

        this.customDate = entryField({
            hint: 'YYYY-MM-DD',
            width: 118,
            xExpand: false,
            accessibleName: 'Earlier start date',
            onChanged: () => this._onFormChanged(),
        });
        this.customTime = entryField({
            hint: 'HH:MM',
            width: 78,
            xExpand: false,
            accessibleName: 'Earlier start time',
            onChanged: () => this._onFormChanged(),
        });
        this.customBox = hbox(
            'tt-row',
            [
                label('Earlier start', 'tt-muted'),
                this.customDate,
                this.customTime,
                label('local time', 'tt-muted'),
            ],
            {x_expand: true}
        );

        this.formError = wrapLabel('', 'tt-error', 0);

        this.formBox = vbox(
            'tt-form tt-timer-form',
            [
                taskRow,
                controlsRow,
                this.startHint,
                this.customBox,
                this.formError,
            ],
            {x_expand: true}
        );
    }

    _buildRunningArea() {
        this.runningTask = label('', 'tt-section-title', {x_expand: true});
        ellipsize(this.runningTask);
        this.runningMeta = label('', 'tt-muted', {x_expand: true});
        ellipsize(this.runningMeta);

        const info = vbox(
            'tt-running-info',
            [
                label('Tracking now', 'tt-muted'),
                this.runningTask,
                this.runningMeta,
            ],
            {x_expand: true}
        );

        this.runningTime = label('00:00', 'tt-h1 tt-running-time');

        this.stopIcon = icon('media-playback-stop-symbolic', {
            size: 18,
            styleClass: 'tt-icon tt-icon-light',
        });
        this.stopIcon.x_align = Clutter.ActorAlign.CENTER;
        this.stopBtn = new St.Button({
            style_class: 'tt-start-btn tt-stop-btn',
            can_focus: true,
            reactive: true,
            width: 44,
            height: 44,
            y_align: Clutter.ActorAlign.CENTER,
            child: this.stopIcon,
            accessible_name: 'Stop timer',
        });
        this.stopBtn.connect('clicked', () => this._onStopClicked());

        const runningCard = hbox(
            'tt-running-card',
            [info, this.runningTime, this.stopBtn],
            {x_expand: true}
        );

        this.runningError = wrapLabel('', 'tt-error', 0);

        this.runningArea = vbox(
            'tt-form',
            [runningCard, this.runningError],
            {x_expand: true}
        );
    }

    _buildEntriesPanel() {
        this.entriesTitle = label('Previous entries', 'tt-section-title', {x_expand: true});
        ellipsize(this.entriesTitle);

        this.historyDd = createDropdownButton({
            accessibleName: 'History project filter',
            onClick: anchor => this._openHistoryDropdown(anchor),
        });
        this.historyDd.button.x_expand = false;
        this.historyDd.button.add_style_class_name('tt-history-toggle');

        this.entriesTitleRow = hbox(
            'tt-row',
            [this.entriesTitle, this.historyDd.button],
            {x_expand: true}
        );

        this.entriesList = vbox('tt-entries-list');
        const scroll = makeScroll(this.entriesList, {
            styleClass: 'tt-entries-scroll',
            xExpand: true,
            yExpand: true,
            vPolicy: St.PolicyType.AUTOMATIC,
        });

        this.entriesPanel = vbox('tt-entries-panel', [scroll], {
            x_expand: true,
            y_expand: true,
        });
    }

    _buildCountdownArea() {
        // --- Countdown setup form ---
        this.countdownDurationEntry = entryField({
            hint: 'Minutes',
            text: '60',
            width: 100,
            xExpand: false,
            accessibleName: 'Countdown duration in minutes',
            onChanged: () => this._onCountdownFormChanged(),
            onActivate: () => this._onStartCountdownClicked(),
        });

        this.countdownStartBtn = button('Start countdown', {
            styleClass: 'tt-btn tt-primary',
            onClicked: () => this._onStartCountdownClicked(),
        });

        this.countdownError = wrapLabel('', 'tt-error', 0);

        this.countdownSetupBox = vbox(
            'tt-form',
            [
                label('Timer', 'tt-section-title', {x_expand: true}),
                label('Set a countdown duration.', 'tt-muted', {x_expand: true}),
                hbox('tt-row', [
                    this.countdownDurationEntry,
                    label('Minutes', 'tt-muted'),
                ], {x_expand: true}),
                hbox('tt-row', [spacer(true), this.countdownStartBtn], {x_expand: true}),
                this.countdownError,
            ],
            {x_expand: true}
        );

        // --- Countdown running card ---
        this.countdownTime = label('00:00', 'tt-h1 tt-countdown-time');
        this.countdownRemainingLabel = label('Time remaining', 'tt-muted', {x_expand: true});

        this.countdownCancelBtn = button('Cancel', {
            styleClass: 'tt-btn',
            onClicked: () => this._onCancelCountdownClicked(),
        });

        this.countdownRunningError = wrapLabel('', 'tt-error', 0);

        const countdownCard = hbox(
            'tt-running-card',
            [
                vbox('tt-running-info', [this.countdownRemainingLabel], {x_expand: true}),
                this.countdownTime,
                this.countdownCancelBtn,
            ],
            {x_expand: true}
        );

        this.countdownRunningBox = vbox(
            'tt-form',
            [countdownCard, this.countdownRunningError],
            {x_expand: true}
        );

        this.countdownArea = vbox(
            'tt-page-countdown',
            [this.countdownSetupBox, this.countdownRunningBox],
            {x_expand: true, y_expand: true}
        );
    }

    _selectedProject() {
        return this._projects.find(project => project.id === this._projectId) || null;
    }

    _selectedType() {
        const project = this._selectedProject();
        if (!project)
            return null;
        return project.task_types.find(type => type.id === this._typeId) || null;
    }

    setSnapshot(snapshot) {
        if (this._destroyed)
            return;
        this._snapshot = snapshot || null;

        const projects = Array.isArray(snapshot?.projects) ? snapshot.projects : [];
        this._projects = projects.map(project => ({
            id: project.id,
            name: project.name,
            task_types: Array.isArray(project.task_types)
                ? project.task_types.map(type => ({id: type.id, name: type.name}))
                : [],
        }));

        let project = this._projects.find(item => item.id === this._projectId);
        if (!project) {
            this._projectId = '';
            this._typeId = '';
        } else if (this._typeId && !project.task_types.some(type => type.id === this._typeId)) {
            this._typeId = '';
        }

        const active = snapshot?.active || null;
        if (active) {
            const activeProject = this._projects.find(item => item.id === active.project_id);
            if (activeProject) {
                this._projectId = activeProject.id;
                this._typeId = active.task_type_id;
            }
        }

        this._mode = snapshot?.mode === 'timer' ? 'timer' : 'time_tracker';
        this._countdown = snapshot?.countdown || null;

        if (this._historyFollowProject)
            this._historyProjectId = this._projectId || '';
        if (!this._historyFollowProject && this._historyProjectId &&
            !this._projects.some(item => item.id === this._historyProjectId)) {
            // The filtered project was archived or deleted; fall back to all.
            this._historyProjectId = '';
            this._historyFollowProject = true;
        }

        this._updateDropdowns();
        this._updateHistoryDropdown();
        this._setActive(active);
        this._updateStartState();
        this._updateCountdownState();
        this._updateMode();
    }

    _updateDropdowns() {
        const project = this._selectedProject();
        this.projectDd.setText(project ? project.name : 'Project', !project);

        if (!project) {
            this.typeDd.setText('Task Type', true);
            this.typeDd.setEnabled(false);
        } else {
            this.typeDd.setEnabled(true);
            const type = project.task_types.find(item => item.id === this._typeId);
            this.typeDd.setText(type ? type.name : 'Task Type', !type);
        }
    }

    _updateHistoryDropdown() {
        const all = this._historyProjectId === '';
        const project = all
            ? null
            : this._projects.find(item => item.id === this._historyProjectId) || null;
        this.historyDd.setText(!all && project ? project.name : 'All projects');
        this.entriesTitle.text = !all && project
            ? `Previous entries — ${project.name}`
            : 'Previous entries — All projects';
    }

    _openHistoryDropdown(anchor) {
        if (this._destroyed)
            return;
        const items = [
            {
                label: 'All projects',
                selected: this._historyProjectId === '',
                onActivate: () => this._selectHistoryProject(''),
            },
            ...this._projects.map(project => ({
                label: project.name,
                selected: project.id === this._historyProjectId,
                onActivate: () => this._selectHistoryProject(project.id),
            })),
        ];
        this.ctx.overlay.openDropdown({
            anchor,
            items,
            emptyText: 'No projects yet.',
            note: 'History covers the last 30 days. This filter does not change the start form above.',
        });
    }

    _selectHistoryProject(id) {
        if (this._destroyed)
            return;
        if (id !== '' && !this._projects.some(project => project.id === id))
            return;
        if (this._historyProjectId === id && this._historyFollowProject === (id !== ''))
            return;
        this._historyProjectId = id;
        this._historyFollowProject = id !== '';
        this._updateHistoryDropdown();
        this._renderEntries(null, 'loading');
        this.refresh();
    }

    _setActive(active) {
        this._active = active || null;
        if (this._mode !== 'time_tracker') {
            // In timer mode the tracking form/running area stays hidden;
            // _updateMode handles visibility.
            return;
        }
        if (this._active) {
            this.formBox.hide();
            this.runningArea.show();
            this.runningTask.text = this._active.task_name || 'Tracked task';
            const project = this._projects.find(item => item.id === this._active.project_id);
            const type = project?.task_types.find(item => item.id === this._active.task_type_id);
            this.runningMeta.text = `${project?.name || 'Unknown project'} · ${type?.name || 'Unknown task type'}`;
            // The stop button is disabled while a stop request is in flight and
            // after a successful stop until the next snapshot. Re-enable it
            // whenever a timer is shown so it never stays disabled.
            setEnabled(this.stopBtn, !this._stopBusy);
            this._tickRunning();
        } else {
            this.runningArea.hide();
            this.formBox.show();
            if (this.runningError.visible)
                this.runningError.hide();
        }
    }

    _tickRunning() {
        if (this._destroyed || !this._active)
            return;
        const elapsed = Math.max(0, Math.floor(Date.now() / 1000 - Number(this._active.start_ts || 0)));
        const text = formatClock(elapsed);
        if (this.runningTime.text !== text)
            this.runningTime.text = text;
    }

    _updateMode() {
        if (this._destroyed)
            return;
        const isTimer = this._mode === 'timer';

        // Tracking-mode widgets
        this.formBox.visible = !isTimer && !this._active;
        this.runningArea.visible = !isTimer && !!this._active;

        // History widgets only in time_tracker mode
        this._historyDivider.visible = !isTimer;
        this.entriesTitleRow.visible = !isTimer;
        this.entriesPanel.visible = !isTimer;

        // Countdown widgets only in timer mode
        this.countdownArea.visible = isTimer;
        if (isTimer) {
            if (this._countdown) {
                this.countdownSetupBox.hide();
                this.countdownRunningBox.show();
                setEnabled(this.countdownCancelBtn, !this._cancelCountdownBusy);
                this._tickCountdown();
            } else {
                this.countdownRunningBox.hide();
                this.countdownSetupBox.show();
                this._updateCountdownState();
            }
        }
    }

    _updateCountdownState() {
        if (this._destroyed)
            return;
        const text = this.countdownDurationEntry.text.trim();
        const minutes = Number(text);
        let hint = '';
        if (!text)
            hint = 'Enter a duration.';
        else if (!Number.isFinite(minutes) || minutes <= 0)
            hint = 'Enter a positive number of minutes.';
        else if (minutes > 10080)
            hint = 'Duration cannot exceed 7 days (10080 minutes).';

        this._validCountdown = hint === '';
        this._countdownSeconds = this._validCountdown ? minutes * 60 : 0;

        setEnabled(this.countdownStartBtn, this._validCountdown && !this._countdownBusy);
    }

    _tickCountdown() {
        if (this._destroyed || !this._countdown)
            return;
        const endTs = Number(this._countdown.end_ts || 0);
        const remaining = Math.max(0, Math.ceil(endTs - Date.now() / 1000));
        const text = formatClock(remaining);
        if (this.countdownTime.text !== text)
            this.countdownTime.text = text;
    }

    _onCountdownFormChanged() {
        if (this._destroyed)
            return;
        showMessage(this.countdownError, '');
        setFieldInvalid(this.countdownDurationEntry, false);
        this._updateCountdownState();
    }

    async _onStartCountdownClicked() {
        if (this._destroyed || this._countdownBusy)
            return;
        this._updateCountdownState();
        if (!this._validCountdown) {
            setFieldInvalid(this.countdownDurationEntry, true);
            showMessage(this.countdownError, 'Enter a valid duration.');
            return;
        }

        this._countdownBusy = true;
        setEnabled(this.countdownStartBtn, false);
        showMessage(this.countdownError, '');
        setFieldInvalid(this.countdownDurationEntry, false);

        let res;
        try {
            res = await this.ctx.mutate('StartCountdown', new GLib.Variant('(d)', [this._countdownSeconds]));
        } finally {
            this._countdownBusy = false;
        }
        if (this._destroyed)
            return;

        if (!res || !res.ok) {
            setFieldInvalid(this.countdownDurationEntry, true);
            showMessage(this.countdownError, formatError(res, 'Could not start the countdown.'));
            this._updateCountdownState();
            return;
        }
        // Keep the panel open so the running remaining time is visible.
        // The snapshot will switch to the running card via _updateMode.
    }

    async _onCancelCountdownClicked() {
        if (this._destroyed || this._cancelCountdownBusy)
            return;
        this._cancelCountdownBusy = true;
        setEnabled(this.countdownCancelBtn, false);
        showMessage(this.countdownRunningError, '');

        let res;
        try {
            res = await this.ctx.mutate('CancelCountdown', null);
        } finally {
            this._cancelCountdownBusy = false;
        }
        if (this._destroyed)
            return;

        if (!res || !res.ok) {
            setEnabled(this.countdownCancelBtn, true);
            showMessage(this.countdownRunningError, formatError(res, 'Could not cancel the countdown.'));
        }
    }

    tick() {
        if (this._mode === 'timer')
            this._tickCountdown();
        else
            this._tickRunning();
    }

    focusInput() {
        if (this._destroyed)
            return;
        if (this._mode === 'timer') {
            if (!this._countdown)
                this.countdownDurationEntry.grab_key_focus();
            return;
        }
        if (this._active)
            return;
        this.taskEntry.grab_key_focus();
    }

    _onFormChanged() {
        if (this._destroyed)
            return;
        showMessage(this.formError, '');
        setFieldInvalid(this.taskEntry, false);
        setFieldInvalid(this.customDate, false);
        setFieldInvalid(this.customTime, false);
        this._updateStartState();
    }

    _updateStartState() {
        let hint = '';

        if (this._active) {
            setEnabled(this.startBtn, false);
            this._validStart = false;
            this.startHint.hide();
            return;
        }

        const task = this.taskEntry.text.trim();
        const project = this._selectedProject();
        const type = this._selectedType();
        let startTs = 0;

        if (!task)
            hint = 'Enter a task name.';
        else if (!project)
            hint = this._projects.length > 0 ? 'Choose a project.' : 'Create a project in Projects first.';
        else if (!type)
            hint = project.task_types.length > 0 ? 'Choose a task type.' : 'Create a task type in Projects first.';
        else if (this._startMode === 'earlier') {
            startTs = epochFromLocalFields(this.customDate.text, this.customTime.text);
            if (startTs === null)
                hint = 'Enter a valid earlier date and time.';
            else if (isFutureEpoch(startTs, Date.now() / 1000, 2))
                hint = 'Start time cannot be in the future.';
        }

        this._validStart = hint === '' && !!task && !!project && !!type;
        this._startTs = this._startMode === 'earlier' && startTs !== null ? startTs : 0;

        this.startHint.text = hint;
        if (hint)
            this.startHint.show();
        else
            this.startHint.hide();

        setEnabled(this.startBtn, this._validStart);
    }

    _openProjectDropdown(anchor) {
        if (this._destroyed)
            return;
        const items = this._projects.map(project => ({
            label: project.name,
            selected: project.id === this._projectId,
            onActivate: () => this._selectProject(project.id),
        }));
        this.ctx.overlay.openDropdown({
            anchor,
            items,
            emptyText: 'No projects yet.',
            note: NOTE_PROJECTS,
        });
    }

    _openTypeDropdown(anchor) {
        if (this._destroyed)
            return;
        const project = this._selectedProject();
        if (!project)
            return;
        const items = project.task_types.map(type => ({
            label: type.name,
            selected: type.id === this._typeId,
            onActivate: () => this._selectType(type.id),
        }));
        this.ctx.overlay.openDropdown({
            anchor,
            items,
            emptyText: 'No task types in this project yet.',
            note: NOTE_TYPES,
        });
    }

    _openStartFromDropdown(anchor) {
        if (this._destroyed)
            return;
        this.ctx.overlay.openDropdown({
            anchor,
            width: 320,
            items: [
                {
                    label: 'Now',
                    selected: this._startMode === 'now',
                    onActivate: () => this._setStartMode('now'),
                },
                {
                    label: 'Earlier date and time…',
                    selected: this._startMode === 'earlier',
                    onActivate: () => this._setStartMode('earlier'),
                },
            ],
            note: 'Earlier time uses your local date and time. Future times are not allowed.',
        });
    }

    _setStartMode(mode) {
        if (this._destroyed)
            return;
        this._startMode = mode === 'earlier' ? 'earlier' : 'now';

        if (this._startMode === 'earlier') {
            if (!this.customDate.text.trim() || !this.customTime.text.trim()) {
                const defaults = earlierDefault();
                this.customDate.text = defaults.date;
                this.customTime.text = defaults.time;
            }
            this.startFromDd.setText('Start from: Earlier');
            this.customBox.show();
        } else {
            this.startFromDd.setText('Start from: Now');
            this.customBox.hide();
        }

        showMessage(this.formError, '');
        setFieldInvalid(this.customDate, false);
        setFieldInvalid(this.customTime, false);
        this._updateStartState();
    }

    _selectProject(id) {
        if (this._destroyed || !this._projects.some(project => project.id === id))
            return;
        if (this._projectId !== id) {
            this._projectId = id;
            this._typeId = '';
        }
        showMessage(this.formError, '');
        this._updateDropdowns();
        this._updateStartState();
        if (this._historyFollowProject && this._historyProjectId !== id) {
            this._historyProjectId = id;
            this._updateHistoryDropdown();
            this._renderEntries(null, 'loading');
            this.refresh();
        }
    }

    _selectType(id) {
        if (this._destroyed)
            return;
        const project = this._selectedProject();
        if (!project || !project.task_types.some(type => type.id === id))
            return;
        this._typeId = id;
        showMessage(this.formError, '');
        this._updateDropdowns();
        this._updateStartState();
    }

    _resetStartForm() {
        this.taskEntry.text = '';
        this._startMode = 'now';
        this._startTs = 0;
        this.startFromDd.setText('Start from: Now');
        this.customBox.hide();
        this.customDate.text = '';
        this.customTime.text = '';
        showMessage(this.formError, '');
        setFieldInvalid(this.taskEntry, false);
        setFieldInvalid(this.customDate, false);
        setFieldInvalid(this.customTime, false);
        this._updateStartState();
    }

    async _onStartClicked() {
        if (this._destroyed || this._startBusy)
            return;
        this._updateStartState();
        if (!this._validStart)
            return;

        this._startBusy = true;
        setEnabled(this.startBtn, false);
        showMessage(this.formError, '');
        setFieldInvalid(this.customDate, false);
        setFieldInvalid(this.customTime, false);

        const startTs = this._startMode === 'now' ? 0 : this._startTs;
        const args = [
            this.taskEntry.text.trim(),
            this._projectId,
            this._typeId,
            startTs,
        ];

        let res;
        try {
            res = await this.ctx.mutate('StartTimer', new GLib.Variant('(sssd)', args));
        } finally {
            this._startBusy = false;
        }
        if (this._destroyed)
            return;

        if (!res || !res.ok) {
            if (this._startMode === 'earlier') {
                setFieldInvalid(this.customDate, true);
                setFieldInvalid(this.customTime, true);
            }
            showMessage(this.formError, formatError(res, 'Could not start the timer.'));
            this._updateStartState();
            return;
        }

        this._resetStartForm();
        this.ctx.closePanel();
    }

    async _onStopClicked() {
        if (this._destroyed || this._stopBusy)
            return;
        this._stopBusy = true;
        setEnabled(this.stopBtn, false);
        showMessage(this.runningError, '');

        let res;
        try {
            res = await this.ctx.mutate('StopTimer', null);
        } finally {
            this._stopBusy = false;
        }
        if (this._destroyed)
            return;

        if (!res || !res.ok) {
            setEnabled(this.stopBtn, true);
            showMessage(this.runningError, formatError(res, 'Could not stop the timer.'));
        }
    }

    refresh() {
        if (this._destroyed)
            return;
        // Avoid fetching history while in timer mode; the history panel is
        // hidden there. When returning to time_tracker mode, setSnapshot
        // triggers a refresh via _updateMode.
        if (this._mode === 'timer')
            return;
        const seq = ++this._loadSeq;
        // An empty project id asks the service for all projects; the service
        // already limits the result to the last 30 local days, newest first.
        const projectId = this._historyProjectId;
        this.ctx.call('GetEntries', new GLib.Variant('(s)', [projectId])).then(res => {
            if (this._destroyed || seq !== this._loadSeq)
                return;
            if (!res || !res.ok) {
                this._renderEntries(null, 'error', formatError(res, 'Could not load entries.'));
                return;
            }
            this._renderEntries(Array.isArray(res.entries) ? res.entries : [], 'ok');
        });
    }

    _renderEntries(entries, state, error = '') {
        if (this._destroyed)
            return;
        clearChildren(this.entriesList);

        if (state === 'loading') {
            this.entriesList.add_child(wrapLabel('Loading entries…', 'tt-empty', 0));
            return;
        }
        if (state === 'error') {
            this.entriesList.add_child(wrapLabel(error || 'Could not load entries.', 'tt-empty tt-error', 0));
            return;
        }
        if (!entries || entries.length === 0) {
            this.entriesList.add_child(wrapLabel(
                this._historyProjectId
                    ? 'No entries for this project yet.'
                    : 'No entries in the last 30 days.',
                'tt-empty',
                0
            ));
            return;
        }

        // The service already sorts newest first, so rows stay in order and a
        // new local-day heading appears whenever the day changes.
        let currentDay = null;
        for (const entry of entries) {
            const parts = splitLocalEpoch(entry.start_ts);
            const day = parts?.date || formatDateYMD(entry.start_ts);
            if (day !== currentDay) {
                currentDay = day;
                this.entriesList.add_child(label(day, 'tt-entry-day', {x_expand: true}));
            }
            this.entriesList.add_child(this._makeEntryRow(entry));
        }
    }

    _makeEntryRow(entry) {
        const taskLabel = label(entry.task_name || '(no task name)', 'tt-entry-task', {
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        ellipsize(taskLabel);

        const metaLabel = label(
            `${entry.project_name || 'Unknown project'} | ${entry.task_type_name || 'Unknown task type'}`,
            'tt-entry-meta',
            {x_expand: true, y_align: Clutter.ActorAlign.CENTER}
        );
        ellipsize(metaLabel);

        const timeLabel = label(formatTimeRange(entry.start_ts, entry.end_ts), 'tt-entry-time', {
            width: 96,
            x_expand: false,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const durationLabel = label(formatDuration(entry.duration), 'tt-entry-duration', {
            width: 62,
            x_expand: false,
            x_align: Clutter.ActorAlign.END,
            y_align: Clutter.ActorAlign.CENTER,
        });

        const taskLine = hbox('tt-entry-card-line', [taskLabel], {x_expand: true});
        const metaLine = hbox('tt-entry-card-line', [
            metaLabel,
            timeLabel,
            durationLabel,
        ], {x_expand: true});

        // The card body is one button; edit/delete remain sibling actions.
        const mainBtn = new St.Button({
            style_class: 'tt-entry-main',
            can_focus: true,
            reactive: true,
            x_expand: true,
            child: vbox('tt-entry-card-lines', [taskLine, metaLine], {
                x_expand: true,
            }),
            accessible_name: `Reuse entry ${entry.task_name || ''}`.trim(),
        });
        mainBtn.taskLabel = taskLabel;
        mainBtn.connect('clicked', () => this._onEntryActivated(entry));

        const editBtn = iconButton('document-edit-symbolic', {
            styleClass: 'tt-icon-btn tt-row-action',
            iconSize: 13,
            accessibleName: 'Edit entry',
            onClicked: () => this._openEditDialog(entry),
        });
        const deleteBtn = iconButton('user-trash-symbolic', {
            styleClass: 'tt-icon-btn tt-row-action',
            iconSize: 13,
            accessibleName: 'Delete entry',
            onClicked: () => this._confirmDelete(entry),
        });
        const actions = hbox('tt-entry-actions', [editBtn, deleteBtn], {
            width: 58,
            x_align: Clutter.ActorAlign.END,
            y_align: Clutter.ActorAlign.CENTER,
        });

        return hbox('tt-entry-row', [mainBtn, actions], {x_expand: true});
    }

    _onEntryActivated(entry) {
        if (this._destroyed)
            return;
        if (this._active) {
            // The start form is hidden while a timer runs; do not touch it.
            showMessage(this.runningError, 'Stop the running timer before reusing an entry.');
            return;
        }

        const project = this._projects.find(item => item.id === entry.project_id);
        if (!project) {
            showMessage(
                this.formError,
                `Project “${entry.project_name || 'Unknown project'}” is archived and cannot be reused.`
            );
            return;
        }
        const type = project.task_types.find(item => item.id === entry.task_type_id);
        if (!type) {
            showMessage(
                this.formError,
                `Task type “${entry.task_type_name || 'Unknown task type'}” is archived and cannot be reused.`
            );
            return;
        }

        this.taskEntry.text = entry.task_name || '';
        this._projectId = project.id;
        this._typeId = type.id;
        this._setStartMode('now');
        this._updateDropdowns();
        this._updateStartState();

        if (this._validStart)
            this.startBtn.grab_key_focus();
        else
            this.taskEntry.grab_key_focus();
    }

    _openEditDialog(entry) {
        if (this._destroyed)
            return;

        const token = ++this._editToken;
        const projects = this._projects;
        let projectId = projects.some(project => project.id === entry.project_id)
            ? entry.project_id
            : '';
        let project = projects.find(item => item.id === projectId) || null;
        let typeId = project && project.task_types.some(type => type.id === entry.task_type_id)
            ? entry.task_type_id
            : '';

        const startParts = splitLocalEpoch(entry.start_ts);
        const endParts = splitLocalEpoch(entry.end_ts);
        const originalStartDate = startParts?.date || '';
        const originalStartTime = startParts?.time || '';
        const originalEndDate = endParts?.date || '';
        const originalEndTime = endParts?.time || '';

        const errorLabel = wrapLabel('', 'tt-error', 430);
        errorLabel.hide();

        const warning = wrapLabel(
            'Choose an active project and task type before saving.',
            'tt-note',
            430
        );
        warning.hide();

        const taskEntry = entryField({
            hint: 'Task name',
            text: entry.task_name || '',
            accessibleName: 'Task name',
            onChanged: () => {
                showMessage(errorLabel, '');
                setFieldInvalid(taskEntry, false);
            },
        });

        const projectDd = createDropdownButton({
            accessibleName: 'Project',
            onClick: anchor => {
                const currentProjects = this._projects;
                this.ctx.overlay.openDropdown({
                    anchor,
                    items: currentProjects.map(item => ({
                        label: item.name,
                        selected: item.id === projectId,
                        onActivate: () => {
                            if (this._editToken !== token)
                                return;
                            projectId = item.id;
                            project = currentProjects.find(p => p.id === item.id) || null;
                            typeId = '';
                            showMessage(errorLabel, '');
                            updateEditDropdowns();
                        },
                    })),
                    emptyText: 'No projects yet.',
                    note: NOTE_PROJECTS,
                });
            },
        });

        const typeDd = createDropdownButton({
            accessibleName: 'Task type',
            onClick: anchor => {
                const currentProject = this._projects.find(item => item.id === projectId);
                if (!currentProject)
                    return;
                this.ctx.overlay.openDropdown({
                    anchor,
                    items: currentProject.task_types.map(type => ({
                        label: type.name,
                        selected: type.id === typeId,
                        onActivate: () => {
                            if (this._editToken !== token)
                                return;
                            typeId = type.id;
                            showMessage(errorLabel, '');
                            updateEditDropdowns();
                        },
                    })),
                    emptyText: 'No task types in this project yet.',
                    note: NOTE_TYPES,
                });
            },
        });

        const updateEditDropdowns = () => {
            const currentProject = this._projects.find(item => item.id === projectId) || null;
            let currentType = null;
            projectDd.setText(currentProject ? currentProject.name : 'Project', !currentProject);
            if (!currentProject) {
                typeDd.setText('Task Type', true);
                typeDd.setEnabled(false);
            } else {
                typeDd.setEnabled(true);
                currentType = currentProject.task_types.find(type => type.id === typeId) || null;
                typeDd.setText(currentType ? currentType.name : 'Task Type', !currentType);
            }
            warning.visible = !currentProject || !currentType;
        };
        updateEditDropdowns();

        const startDate = entryField({
            hint: 'YYYY-MM-DD',
            text: originalStartDate,
            width: 118,
            xExpand: false,
            accessibleName: 'Start date',
            onChanged: () => showMessage(errorLabel, ''),
        });
        const startTime = entryField({
            hint: 'HH:MM',
            text: originalStartTime,
            width: 78,
            xExpand: false,
            accessibleName: 'Start time',
            onChanged: () => showMessage(errorLabel, ''),
        });
        const endDate = entryField({
            hint: 'YYYY-MM-DD',
            text: originalEndDate,
            width: 118,
            xExpand: false,
            accessibleName: 'End date',
            onChanged: () => showMessage(errorLabel, ''),
        });
        const endTime = entryField({
            hint: 'HH:MM',
            text: originalEndTime,
            width: 78,
            xExpand: false,
            accessibleName: 'End time',
            onChanged: () => showMessage(errorLabel, ''),
        });

        const cancelBtn = button('Cancel', {
            onClicked: () => {
                if (this._editToken === token) {
                    this._editToken++;
                    this.ctx.overlay.closeDialog(false);
                }
            },
        });

        const saveBtn = button('Save changes', {
            styleClass: 'tt-btn tt-primary',
            onClicked: async () => {
                if (this._destroyed || this._editToken !== token)
                    return;
                showMessage(errorLabel, '');
                [taskEntry, startDate, startTime, endDate, endTime].forEach(e => setFieldInvalid(e, false));

                const taskName = taskEntry.text.trim();
                let startTs = epochFromLocalFields(startDate.text, startTime.text);
                let endTs = epochFromLocalFields(endDate.text, endTime.text);

                // The fields show local minutes only. Keep the stored seconds
                // for any timestamp the user did not change, so saving a short
                // tracked entry (start and end in the same minute) works and
                // a rename does not shift its exact times.
                if (startTs !== null && startDate.text === originalStartDate &&
                    startTime.text === originalStartTime &&
                    Number.isFinite(Number(entry.start_ts)))
                    startTs = Number(entry.start_ts);
                if (endTs !== null && endDate.text === originalEndDate &&
                    endTime.text === originalEndTime &&
                    Number.isFinite(Number(entry.end_ts)))
                    endTs = Number(entry.end_ts);

                let message = '';
                if (!taskName) {
                    setFieldInvalid(taskEntry, true);
                    message = 'Enter a task name.';
                } else if (!projectId || !typeId) {
                    message = 'Choose a project and task type.';
                } else if (startTs === null || endTs === null) {
                    if (startTs === null) {
                        setFieldInvalid(startDate, true);
                        setFieldInvalid(startTime, true);
                    }
                    if (endTs === null) {
                        setFieldInvalid(endDate, true);
                        setFieldInvalid(endTime, true);
                    }
                    message = 'Enter valid local dates (YYYY-MM-DD) and times (HH:MM).';
                } else if (endTs <= startTs) {
                    setFieldInvalid(endTime, true);
                    message = 'End time must be after start time.';
                } else if (isFutureEpoch(endTs, Date.now() / 1000, 2)) {
                    setFieldInvalid(endDate, true);
                    setFieldInvalid(endTime, true);
                    message = 'End time cannot be in the future.';
                }
                if (message) {
                    showMessage(errorLabel, message);
                    return;
                }

                setEnabled(saveBtn, false);
                let res = null;
                try {
                    res = await this.ctx.mutate('UpdateEntry', new GLib.Variant('(ssssdd)', [
                        entry.id,
                        taskName,
                        projectId,
                        typeId,
                        startTs,
                        endTs,
                    ]));
                } catch (error) {
                    res = null;
                }
                if (this._destroyed || this._editToken !== token)
                    return;
                setEnabled(saveBtn, true);
                if (!res || !res.ok) {
                    showMessage(errorLabel, formatError(res, 'Could not save this entry.'));
                    return;
                }
                this._editToken++;
                this.ctx.overlay.closeDialog(false);
            },
        });
        const actions = hbox('tt-dialog-actions', [spacer(true), cancelBtn, saveBtn], {
            x_expand: true,
        });

        const ddRow = hbox('tt-row', [projectDd.button, typeDd.button], {x_expand: true});

        const card = vbox('tt-dialog', [
            label('Edit entry', 'tt-dialog-title'),
            taskEntry,
            ddRow,
            hbox('tt-row', [
                label('Start', 'tt-muted tt-dialog-label'),
                startDate,
                startTime,
            ]),
            hbox('tt-row', [
                label('End', 'tt-muted tt-dialog-label'),
                endDate,
                endTime,
            ]),
            warning,
            errorLabel,
            actions,
        ], {width: 470});

        this.ctx.overlay.openDialog(card, {
            onClose: () => {
                this._editToken++;
            },
        });

        this._focusLater(taskEntry, token);
    }

    _confirmDelete(entry) {
        if (this._destroyed)
            return;

        const token = ++this._deleteToken;
        const errorLabel = wrapLabel('', 'tt-error', 410);
        errorLabel.hide();

        const text = wrapLabel(
            `Delete “${entry.task_name || 'this entry'}” (${formatDuration(entry.duration)})? It will be removed from reports and backups.`,
            'tt-body',
            410
        );

        const cancelBtn = button('Cancel', {
            onClicked: () => {
                if (this._deleteToken === token) {
                    this._deleteToken++;
                    this.ctx.overlay.closeDialog(false);
                }
            },
        });

        const deleteBtn = button('Delete', {
            styleClass: 'tt-btn tt-danger',
            onClicked: async () => {
                if (this._destroyed || this._deleteToken !== token)
                    return;
                showMessage(errorLabel, '');
                setEnabled(deleteBtn, false);
                let res = null;
                try {
                    res = await this.ctx.mutate('DeleteEntry', new GLib.Variant('(s)', [entry.id]));
                } catch (error) {
                    res = null;
                }
                if (this._destroyed || this._deleteToken !== token)
                    return;
                setEnabled(deleteBtn, true);
                if (!res || !res.ok) {
                    showMessage(errorLabel, formatError(res, 'Could not delete this entry.'));
                    return;
                }
                this._deleteToken++;
                this.ctx.overlay.closeDialog(false);
            },
        });

        const actions = hbox('tt-dialog-actions', [spacer(true), cancelBtn, deleteBtn], {
            x_expand: true,
        });

        const card = vbox('tt-dialog', [
            label('Delete entry?', 'tt-dialog-title'),
            text,
            errorLabel,
            actions,
        ], {width: 450});

        this.ctx.overlay.openDialog(card, {
            onClose: () => {
                this._deleteToken++;
            },
        });
    }

    _focusLater(actor, token) {
        if (this._destroyed || !actor)
            return;
        GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            if (this._destroyed || this._editToken !== token)
                return GLib.SOURCE_REMOVE;
            try {
                if (actor.get_stage())
                    actor.grab_key_focus();
            } catch (error) {
                // The dialog may have closed before idle focus ran.
            }
            return GLib.SOURCE_REMOVE;
        });
    }

    destroy() {
        if (this._destroyed)
            return;
        this._destroyed = true;
        this._loadSeq++;
        this._editToken++;
        this._deleteToken++;
        this._projects = [];
        this._snapshot = null;
        this._active = null;
        this._countdown = null;
        this.ctx = null;
    }
}
