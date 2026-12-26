import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';

import {DEFAULT_REPO_NAME} from '../format.js';
import {
    button,
    createDropdownButton,
    ellipsize,
    entryField,
    hbox,
    icon,
    label,
    makeScroll,
    setEnabled,
    showMessage,
    spacer,
    vbox,
    wrapLabel,
} from '../widgets.js';

const VERIFY_URI = 'https://github.com/login/device';
const CONTENT_WIDTH = 0;

const WEEK_STARTS = [
    {id: 'monday', label: 'Monday'},
    {id: 'tuesday', label: 'Tuesday'},
    {id: 'wednesday', label: 'Wednesday'},
    {id: 'thursday', label: 'Thursday'},
    {id: 'friday', label: 'Friday'},
    {id: 'saturday', label: 'Saturday'},
    {id: 'sunday', label: 'Sunday'},
];
const DEFAULT_WEEK_START = 'saturday';

const PROVIDERS = {
    github: {
        id: 'github',
        label: 'GitHub',
        connectLabel: 'Connect GitHub',
        disconnectLabel: 'Disconnect GitHub',
        accountTitle: 'GitHub account',
        clientIdHint: 'GitHub App Client ID',
        clientIdHelp:
            'Use the Client ID of the GitHub App registered for Time Tracker. Device Flow must be enabled on that app.',
        defaultVerifyUri: VERIFY_URI,
    },
    google_drive: {
        id: 'google_drive',
        label: 'Google Drive',
        connectLabel: 'Connect Google Drive',
        disconnectLabel: 'Disconnect Google Drive',
        accountTitle: 'Cloud account',
        clientIdHint: 'Google OAuth Client ID',
        clientIdHelp:
            'Use the Client ID of a Google Cloud OAuth client configured for Time Tracker. Sign-in opens a browser consent page.',
        defaultVerifyUri: '',
    },
};

function formatError(res, fallback) {
    return res && typeof res.error === 'string' && res.error ? res.error : fallback;
}

function setEntryEnabled(entry, enabled) {
    entry.reactive = enabled;
    entry.can_focus = enabled;
    entry.opacity = enabled ? 255 : 120;
}

function makePasswordEntry(entry) {
    if (entry?.clutter_text && entry.clutter_text.set_password_char)
        entry.clutter_text.set_password_char('•');
    return entry;
}

export class SettingsPage {
    constructor(ctx) {
        this.ctx = ctx;

        this._destroyed = false;
        this._snapshot = null;
        this._cloudProvider = 'github';
        this._mode = 'time_tracker';
        this._modeActionPending = false;
        this._weekStart = DEFAULT_WEEK_START;
        this._weekStartActionPending = false;
        this._cloud = {};
        this._github = {};
        this._googleDrive = {};
        this._sync = {};
        this._settingText = false;
        this._clientIdTouched = false;
        this._clientSecretTouched = false;
        this._repoNameTouched = false;
        this._loginActionPending = false;
        this._repoActionPending = false;
        this._lastOpenedCode = '';
        this._lastOpenedGoogleUri = '';
        this._disconnectToken = 0;

        this.content = vbox('tt-settings', [], {x_expand: true});
        this.content.add_child(this._buildModeCard());
        this.content.add_child(this._buildWeekStartCard());
        this.content.add_child(this._buildAccountCard());
        this.content.add_child(this._buildBackupCard());
        this.content.add_child(this._buildHelpCard());

        this.root = makeScroll(this.content, {
            styleClass: 'tt-settings-scroll',
            xExpand: true,
            yExpand: true,
            vPolicy: St.PolicyType.AUTOMATIC,
        });

        this._applyState();
    }

    _buildModeCard() {
        this.timeTrackerModeBtn = button('Time Tracker', {
            styleClass: 'tt-btn tt-toggle',
            onClicked: () => this._onModeClicked('time_tracker'),
        });
        this.timerModeBtn = button('Timer', {
            styleClass: 'tt-btn tt-toggle',
            onClicked: () => this._onModeClicked('timer'),
        });
        this.modeError = wrapLabel('', 'tt-error', 0);
        this.modeError.hide();

        const modeRow = hbox('tt-row', [
            this.timeTrackerModeBtn,
            this.timerModeBtn,
            spacer(true),
        ], {x_expand: true});

        return vbox('tt-settings-card', [
            label('Mode', 'tt-section-title'),
            wrapLabel(
                'Time Tracker records work entries. Timer counts down a chosen duration.',
                'tt-note',
                0
            ),
            modeRow,
            this.modeError,
        ], {x_expand: true});
    }

    _buildWeekStartCard() {
        this.weekStartDd = createDropdownButton({
            accessibleName: 'Week starts on',
            onClick: anchor => this._openWeekStartDropdown(anchor),
        });
        this.weekStartDd.setText('Saturday');

        this.weekStartError = wrapLabel('', 'tt-error', CONTENT_WIDTH);
        this.weekStartError.hide();

        return vbox('tt-settings-card', [
            label('Week starts on', 'tt-section-title'),
            wrapLabel(
                'Weekly dashboard periods begin on this day. Existing entries are not changed.',
                'tt-note',
                CONTENT_WIDTH
            ),
            hbox('tt-row', [this.weekStartDd.button], {x_expand: true}),
            this.weekStartError,
        ], {x_expand: true});
    }

    _weekStartLabel(id) {
        return (WEEK_STARTS.find(day => day.id === id) || WEEK_STARTS[5]).label;
    }

    _updateWeekStartDropdown() {
        if (!this.weekStartDd)
            return;
        this.weekStartDd.setText(this._weekStartLabel(this._weekStart));
    }

    _openWeekStartDropdown(anchor) {
        if (this._destroyed || this._weekStartActionPending)
            return;
        const items = WEEK_STARTS.map(day => ({
            label: day.label,
            selected: day.id === this._weekStart,
            onActivate: () => this._onWeekStartSelected(day.id),
        }));
        this.ctx.overlay.openDropdown({
            anchor,
            items,
            note: 'This only changes how weekly dashboard periods are grouped.',
        });
    }

    async _onWeekStartSelected(day) {
        if (this._destroyed || this._weekStartActionPending || day === this._weekStart)
            return;
        showMessage(this.weekStartError, '');
        this._weekStartActionPending = true;
        let res = null;
        try {
            res = await this.ctx.mutate(
                'SetWeekStart',
                new GLib.Variant('(s)', [day])
            );
        } catch (error) {
            res = null;
        }
        if (this._destroyed)
            return;
        this._weekStartActionPending = false;

        if (res && res.ok && res.snapshot) {
            this.setSnapshot(res.snapshot);
        } else {
            showMessage(
                this.weekStartError,
                formatError(res, 'Could not save the week start day.')
            );
            this._updateWeekStartDropdown();
        }
    }

    _buildHelpCard() {
        const text = wrapLabel(
            'Time Tracker signs in with a cloud provider using the browser. GitHub uses the device flow; Google Drive uses OAuth with a browser consent page. Access keys are kept in GNOME Keyring.',
            'tt-note',
            CONTENT_WIDTH
        );
        return vbox('tt-settings-card', [
            label('About cloud access', 'tt-section-title'),
            text,
        ], {x_expand: true});
    }

    _buildAccountCard() {
        // Provider toggle.
        this.githubToggleBtn = button('GitHub', {
            styleClass: 'tt-btn tt-toggle',
            onClicked: () => this._onProviderClicked('github'),
        });
        this.googleDriveToggleBtn = button('Google Drive', {
            styleClass: 'tt-btn tt-toggle',
            onClicked: () => this._onProviderClicked('google_drive'),
        });

        const providerToggleRow = hbox('tt-row', [
            this.githubToggleBtn,
            this.googleDriveToggleBtn,
            spacer(true),
        ], {x_expand: true});

        // Disconnected / signing-in view.
        this.clientIdEntry = entryField({
            hint: 'Client ID',
            accessibleName: 'Client ID',
            onChanged: () => {
                if (this._settingText)
                    return;
                this._clientIdTouched = true;
                showMessage(this.clientError, '');
            },
            onActivate: () => {
                if (!this._loginActionPending)
                    this._onConnectClicked();
            },
        });

        // Google OAuth client secret (password field).
        this.clientSecretEntry = makePasswordEntry(entryField({
            hint: 'Client secret',
            accessibleName: 'Client secret',
            onChanged: () => {
                if (this._settingText)
                    return;
                this._clientSecretTouched = true;
                showMessage(this.clientError, '');
            },
            onActivate: () => {
                if (!this._loginActionPending)
                    this._onConnectClicked();
            },
        }));

        this.connectBtn = button('Connect', {
            styleClass: 'tt-btn tt-primary',
            onClicked: () => this._onConnectClicked(),
        });

        const clientRow = hbox('tt-row', [this.clientIdEntry, this.connectBtn], {
            x_expand: true,
        });

        this.clientSecretRow = hbox('tt-row', [this.clientSecretEntry], {
            x_expand: true,
        });

        this.clientError = wrapLabel('', 'tt-error', CONTENT_WIDTH);
        this.clientError.hide();
        this.loginErrorLabel = wrapLabel('', 'tt-error', CONTENT_WIDTH);
        this.loginErrorLabel.hide();
        this.startingLabel = label('Starting sign-in…', 'tt-muted');
        this.startingLabel.hide();

        this.clientIdLabel = label('Client ID', 'tt-muted tt-small');
        this.clientSecretLabel = label('Client secret', 'tt-muted tt-small');
        this.clientIdHelpLabel = wrapLabel('', 'tt-note', CONTENT_WIDTH);
        this.googleDriveNote = wrapLabel(
            'Google sign-in opens a browser consent page. Backups go to a private app-data folder in your Google Drive.',
            'tt-note',
            CONTENT_WIDTH
        );
        this.googleDriveNote.hide();

        this.clientEntryBox = vbox('tt-col', [
            this.clientIdLabel,
            clientRow,
            this.clientSecretLabel,
            this.clientSecretRow,
            this.clientIdHelpLabel,
            this.googleDriveNote,
        ], {x_expand: true});

        // Awaiting approval in the browser.
        this.codeLabel = label('', 'tt-code tt-mono', {
            x_align: Clutter.ActorAlign.CENTER,
        });

        this.copyCodeBtn = button('Copy code', {
            onClicked: () => this._copyCode(this._cloud.user_code || ''),
        });
        this.openBrowserBtn = button('Open browser', {
            styleClass: 'tt-btn tt-primary',
            onClicked: () => this._openBrowser(),
        });
        this.cancelLoginBtn = button('Cancel', {
            onClicked: () => this._onCancelLogin(),
        });

        const codeActions = hbox('tt-row', [
            this.copyCodeBtn,
            this.openBrowserBtn,
            spacer(true),
            this.cancelLoginBtn,
        ], {x_expand: true});

        this.codeHint = wrapLabel('', 'tt-note', CONTENT_WIDTH);
        this.approvalInstruction = wrapLabel('', 'tt-muted', CONTENT_WIDTH);

        this.awaitingBox = vbox('tt-awaiting-card', [
            label('Approve in your browser', 'tt-section-title'),
            this.approvalInstruction,
            this.codeLabel,
            this.codeHint,
            codeActions,
            label('Waiting for approval…', 'tt-muted'),
        ], {x_expand: true});
        this.awaitingBox.hide();

        this.disconnectedBox = vbox('tt-col', [
            wrapLabel(
                'Sign in with your cloud provider in your browser. No password or access key is typed here.',
                'tt-muted',
                CONTENT_WIDTH
            ),
            this.clientEntryBox,
            this.clientError,
            this.startingLabel,
            this.loginErrorLabel,
            this.awaitingBox,
        ], {x_expand: true});

        // Connected view.
        this.connectedLabel = label('Connected', 'tt-section-title', {
            x_expand: true,
        });
        ellipsize(this.connectedLabel);

        this.disconnectBtn = button('Disconnect', {
            onClicked: () => this._confirmDisconnect(),
        });

        const connectedRow = hbox('tt-row', [
            icon('object-select-symbolic', {size: 16, styleClass: 'tt-icon tt-icon-success'}),
            this.connectedLabel,
            this.disconnectBtn,
        ], {x_expand: true});

        this.connectedNote = wrapLabel(
            'Automatic backup starts after you connect a repository below.',
            'tt-note',
            CONTENT_WIDTH
        );

        this.connectedBox = vbox('tt-col', [connectedRow, this.connectedNote], {
            x_expand: true,
        });
        this.connectedBox.hide();

        this.accountTitleLabel = label('Cloud account', 'tt-section-title');

        this.accountCard = vbox('tt-settings-card', [
            this.accountTitleLabel,
            providerToggleRow,
            this.disconnectedBox,
            this.connectedBox,
        ], {x_expand: true});

        return this.accountCard;
    }

    _buildBackupCard() {
        // No repository connected yet.
        this.repoNameEntry = entryField({
            hint: 'Repository name',
            text: DEFAULT_REPO_NAME,
            accessibleName: 'Repository name',
            onChanged: () => {
                if (this._settingText)
                    return;
                this._repoNameTouched = true;
                showMessage(this.repoLocalError, '');
            },
            onActivate: () => {
                if (!this._repoActionPending)
                    this._onCreateRepoClicked();
            },
        });

        this.createRepoBtn = button('Create private repo', {
            styleClass: 'tt-btn tt-primary',
            onClicked: () => this._onCreateRepoClicked(),
        });

        const repoRow = hbox('tt-row', [this.repoNameEntry, this.createRepoBtn], {
            x_expand: true,
        });

        this.repoWorkingLabel = label('Creating or connecting repository…', 'tt-muted');
        this.repoWorkingLabel.hide();
        this.repoSetupErrorLabel = wrapLabel('', 'tt-error', CONTENT_WIDTH);
        this.repoSetupErrorLabel.hide();
        this.repoLocalError = wrapLabel('', 'tt-error', CONTENT_WIDTH);
        this.repoLocalError.hide();

        this.repoSetupBox = vbox('tt-col', [
            wrapLabel(
                'Create a new private repository for your time data. To restore a backup made by this app, enter the same repository name.',
                'tt-muted',
                CONTENT_WIDTH
            ),
            label('Repository name', 'tt-muted tt-small'),
            repoRow,
            this.repoWorkingLabel,
            this.repoSetupErrorLabel,
        ], {x_expand: true});

        // Repository connected.
        this.repoNameLabel = label('', 'tt-section-title', {
            x_expand: true,
        });
        ellipsize(this.repoNameLabel);

        this.syncNowBtn = button('Sync now', {
            onClicked: () => this._onSyncNowClicked(),
        });

        this.repoBranchLabel = label('', 'tt-note');

        this.repoConnectedBox = vbox('tt-col', [
            hbox('tt-row', [
                icon('folder-symbolic', {size: 16, styleClass: 'tt-icon'}),
                this.repoNameLabel,
                this.syncNowBtn,
            ], {x_expand: true}),
            this.repoBranchLabel,
            this.syncStateLabel = label('', 'tt-body'),
            this.syncDetailLabel = wrapLabel('', 'tt-note', CONTENT_WIDTH),
        ], {x_expand: true});
        this.repoConnectedBox.hide();

        this.backupTitleLabel = label('Backup repository', 'tt-section-title');
        this.backupCard = vbox('tt-settings-card', [
            this.backupTitleLabel,
            this.repoSetupBox,
            this.repoConnectedBox,
            this.repoLocalError,
        ], {x_expand: true});
        this.backupCard.hide();

        return this.backupCard;
    }

    setSnapshot(snapshot) {
        if (this._destroyed)
            return;
        this._snapshot = snapshot || null;
        this._mode = snapshot?.mode || 'time_tracker';
        this._weekStart = snapshot?.settings?.week_start || DEFAULT_WEEK_START;
        const previousProvider = this._cloudProvider;
        this._cloudProvider = snapshot?.cloud_provider || 'github';
        if (previousProvider !== this._cloudProvider) {
            this._clientIdTouched = false;
            this._clearClientSecret();
            showMessage(this.clientError, '');
            showMessage(this.loginErrorLabel, '');
            showMessage(this.repoLocalError, '');
        }
        this._cloud = snapshot?.cloud || {};
        this._github = snapshot?.github || {};
        this._googleDrive = snapshot?.google_drive || {};
        this._sync = snapshot?.sync || {};

        const loginStatus = this._cloud.login_status || 'idle';
        if (loginStatus !== 'idle')
            this._loginActionPending = false;

        const repoStatus = this._cloud.repo_setup_status || 'idle';
        if (repoStatus !== 'idle' || this._cloud.repo)
            this._repoActionPending = false;

        this._prefillClientId();
        this._applyState();
    }

    _prefillClientId() {
        if (this._clientIdTouched)
            return;
        const value = this._cloud.client_id || this._cloud.default_client_id || '';
        if (value && this.clientIdEntry.text !== value) {
            this._settingText = true;
            this.clientIdEntry.text = value;
            this._settingText = false;
        }
    }

    _setRepoNameText(value) {
        this._settingText = true;
        this.repoNameEntry.text = value;
        this._settingText = false;
    }

    _clearClientSecret() {
        this._clientSecretTouched = false;
        if (this.clientSecretEntry.text !== '') {
            this._settingText = true;
            this.clientSecretEntry.text = '';
            this._settingText = false;
        }
    }

    _applyModeState() {
        const tracking = this._mode === 'time_tracker';
        this.timeTrackerModeBtn.style_class = tracking
            ? 'tt-btn tt-toggle tt-toggle-active'
            : 'tt-btn tt-toggle';
        this.timerModeBtn.style_class = tracking
            ? 'tt-btn tt-toggle'
            : 'tt-btn tt-toggle tt-toggle-active';

        const busy = !!this._snapshot?.active || !!this._snapshot?.countdown;
        const locked = busy || this._modeActionPending;
        setEnabled(this.timeTrackerModeBtn, tracking || !locked);
        setEnabled(this.timerModeBtn, !tracking || !locked);
    }

    async _onModeClicked(mode) {
        if (this._destroyed || mode === this._mode || this._modeActionPending)
            return;
        showMessage(this.modeError, '');
        this._modeActionPending = true;
        this._applyModeState();

        let res = null;
        try {
            res = await this.ctx.mutate('SetMode', new GLib.Variant('(s)', [mode]));
        } catch (error) {
            res = null;
        }
        if (this._destroyed)
            return;
        this._modeActionPending = false;

        if (res && res.ok && res.snapshot) {
            this.setSnapshot(res.snapshot);
        } else {
            showMessage(
                this.modeError,
                formatError(res, `Could not switch to ${mode === 'timer' ? 'Timer' : 'Time Tracker'}.`)
            );
            this._applyModeState();
        }
    }

    _providerInfo() {
        return PROVIDERS[this._cloudProvider] || PROVIDERS.github;
    }

    _applyState() {
        if (this._destroyed)
            return;

        this._applyModeState();
        this._updateWeekStartDropdown();
        const info = this._providerInfo();
        const cloud = this._cloud || {};
        const connected = !!cloud.connected;
        const loginStatus = cloud.login_status || 'idle';
        const repo = cloud.repo || null;
        const repoStatus = cloud.repo_setup_status || 'idle';
        const isGitHub = this._cloudProvider === 'github';

        // Update toggle button states.
        if (this._cloudProvider === 'github') {
            this.githubToggleBtn.add_style_class_name('tt-toggle-active');
            this.googleDriveToggleBtn.remove_style_class_name('tt-toggle-active');
        } else {
            this.githubToggleBtn.remove_style_class_name('tt-toggle-active');
            this.googleDriveToggleBtn.add_style_class_name('tt-toggle-active');
        }

        // Update dynamic labels.
        this.accountTitleLabel.text = info.accountTitle;
        this.clientIdLabel.text = info.clientIdHint;
        this.clientIdEntry.hint_text = info.clientIdHint;
        this.clientIdEntry.accessible_name = info.clientIdHint;
        this.clientIdHelpLabel.text = info.clientIdHelp;
        this.connectBtn.textLabel.text = info.connectLabel;
        this.disconnectBtn.textLabel.text = info.disconnectLabel;
        this.startingLabel.text = `Starting ${info.label} sign-in…`;

        // Show/hide Google-specific fields.
        const showGoogleFields = !isGitHub;
        this.clientSecretLabel.visible = showGoogleFields;
        this.clientSecretRow.visible = showGoogleFields;
        this.googleDriveNote.visible = showGoogleFields;

        if (connected) {
            this.connectedBox.show();
            this.disconnectedBox.hide();
            const displayName = cloud.login || (isGitHub ? 'github' : 'google');
            this.connectedLabel.text = isGitHub
                ? `Connected as @${displayName}`
                : `Connected as ${displayName}`;
            this._lastOpenedCode = '';
            this._lastOpenedGoogleUri = '';
        } else {
            this.connectedBox.hide();
            this.disconnectedBox.show();
            this.awaitingBox.hide();

            const awaiting = loginStatus === 'awaiting';
            const starting = loginStatus === 'starting' || (this._loginActionPending && loginStatus === 'idle');

            if (awaiting) {
                this.clientEntryBox.hide();
                this.awaitingBox.show();
                this.startingLabel.hide();
                showMessage(this.loginErrorLabel, '');
                setEnabled(this.connectBtn, false);

                if (isGitHub) {
                    const awaitingWithCode = !!cloud.user_code;
                    this.codeLabel.visible = awaitingWithCode;
                    this.copyCodeBtn.visible = awaitingWithCode;
                    this.approvalInstruction.text = awaitingWithCode
                        ? 'Enter this code on GitHub:'
                        : 'Approve sign-in in your browser.';

                    const code = cloud.user_code || '';
                    if (this.codeLabel.text !== code) {
                        this.codeLabel.text = code;
                        this.codeHint.text = 'The code will be copied to your clipboard and your browser will open.';
                    }
                    if (awaitingWithCode && this._lastOpenedCode !== code) {
                        this._lastOpenedCode = code;
                        this._copyAndOpenBrowser(code);
                    }
                } else {
                    // Google Drive: no user code, just open the verification URI.
                    this.codeLabel.visible = false;
                    this.copyCodeBtn.visible = false;
                    this.approvalInstruction.text =
                        'A browser window will open to approve Google Drive access.';

                    const uri = cloud.verification_uri || '';
                    if (uri && this._lastOpenedGoogleUri !== uri) {
                        this._lastOpenedGoogleUri = uri;
                        this.codeHint.text = '';
                        this._openBrowser();
                    }
                }
            } else {
                this.awaitingBox.hide();
                this.clientEntryBox.show();
                this.codeLabel.text = '';
                this._lastOpenedCode = '';
                this._lastOpenedGoogleUri = '';

                if (loginStatus === 'error') {
                    showMessage(
                        this.loginErrorLabel,
                        cloud.login_error || `${info.label} sign-in failed. Try again.`
                    );
                } else {
                    showMessage(this.loginErrorLabel, '');
                }

                if (starting)
                    this.startingLabel.show();
                else
                    this.startingLabel.hide();

                setEnabled(this.connectBtn, !starting);
                setEntryEnabled(this.clientIdEntry, !starting);
                if (showGoogleFields)
                    setEntryEnabled(this.clientSecretEntry, !starting);
            }
        }

        // Backup destination. GitHub needs repository setup; Google Drive uses
        // its private app-data folder as soon as the account is connected.
        this.backupTitleLabel.text = isGitHub ? 'Backup repository' : 'Google Drive backup';
        if (connected) {
            this.backupCard.show();
            if (isGitHub && !repo) {
                this.repoConnectedBox.hide();
                this.repoSetupBox.show();

                const working = repoStatus === 'working' ||
                    (this._repoActionPending && repoStatus === 'idle');
                setEnabled(this.createRepoBtn, !working);
                setEntryEnabled(this.repoNameEntry, !working);
                if (this.createRepoBtn.textLabel)
                    this.createRepoBtn.textLabel.text = working ? 'Working…' : 'Create private repo';
                this.repoWorkingLabel.visible = working;
                showMessage(
                    this.repoSetupErrorLabel,
                    repoStatus === 'error' ? (cloud.repo_setup_error || 'Repository setup failed.') : ''
                );
            } else {
                this.repoSetupBox.hide();
                this.repoConnectedBox.show();
                if (isGitHub) {
                    this.repoNameLabel.text = repo.full_name ||
                        `${repo.owner || ''}/${repo.name || ''}`.replace(/^\/|\/$/g, '');
                    this.repoBranchLabel.text = `Private backup repository · branch ${repo.branch || 'main'}`;
                } else {
                    this.repoNameLabel.text = 'Google Drive · App Data';
                    this.repoBranchLabel.text = 'Private app-data folder · automatic backup';
                }
                this._updateSyncState();
            }
        } else if (isGitHub) {
            this.backupCard.hide();
            this.repoSetupBox.show();
            this.repoConnectedBox.hide();
            this.repoWorkingLabel.hide();
            setEnabled(this.createRepoBtn, false);
            showMessage(this.repoSetupErrorLabel, '');
        } else {
            this.backupCard.hide();
        }

        if (connected) {
            this.connectedNote.text = isGitHub
                ? 'Automatic backup starts after you connect a repository below.'
                : 'Backups are saved to a private app-data folder in your Google Drive.';
        }
    }

    _updateSyncState() {
        const sync = this._sync || {};
        const syncState = sync.state || 'not_connected';
        if (syncState === 'synced') {
            this.syncStateLabel.text = 'All changes are backed up.';
            showMessage(this.syncDetailLabel, '');
        } else if (syncState === 'pending') {
            this.syncStateLabel.text = 'Backup state: Sync pending';
            showMessage(
                this.syncDetailLabel,
                sync.detail || 'Changes are waiting to be uploaded. Failed uploads retry automatically.'
            );
        } else {
            this.syncStateLabel.text = 'Backup state: Not connected';
            showMessage(this.syncDetailLabel, sync.detail || '');
        }
    }

    onShow() {
        if (this._destroyed)
            return;
        this._prefillClientId();
        this._applyState();
    }

    focusInput() {
        if (this._destroyed)
            return;
        if (!this._cloud.connected && this.clientEntryBox.visible)
            this.clientIdEntry.grab_key_focus();
    }

    refresh() {
        // Settings are driven entirely by snapshots and direct actions.
    }

    async _onProviderClicked(provider) {
        if (this._destroyed)
            return;
        if (provider === this._cloudProvider)
            return;

        let res = null;
        try {
            res = await this.ctx.mutate('SetCloudProvider', new GLib.Variant('(s)', [provider]));
        } catch (error) {
            res = null;
        }
        if (this._destroyed)
            return;

        if (res && res.ok && res.snapshot) {
            this.setSnapshot(res.snapshot);
        } else if (!res || !res.ok) {
            const info = PROVIDERS[provider] || PROVIDERS.github;
            showMessage(this.clientError, formatError(res, `Could not switch to ${info.label}.`));
        }
    }

    _copyCode(code) {
        if (!code)
            return false;
        try {
            const clipboard = St.Clipboard.get_default();
            clipboard.set_text(St.ClipboardType.CLIPBOARD, code);
            this.codeHint.text = 'Copied to clipboard. Enter it at github.com/login/device.';
            return true;
        } catch (error) {
            this.codeHint.text = 'Select the code and copy it, then enter it at github.com/login/device.';
            return false;
        }
    }

    _openBrowser() {
        const info = this._providerInfo();
        const uri = this._cloud.verification_uri || info.defaultVerifyUri;
        if (!uri)
            return;

        let opened = false;
        try {
            opened = Gio.AppInfo.launch_default_for_uri(uri, null);
        } catch (error) {
            opened = false;
        }
        if (!opened) {
            this.codeHint.text = `Could not open the browser. Open ${uri} to approve access.`;
            return;
        }

        if (this._cloudProvider === 'github') {
            try {
                const clipboard = St.Clipboard.get_default();
                clipboard.set_text(St.ClipboardType.CLIPBOARD, this._cloud.user_code || '');
                this.codeHint.text = 'Code copied to clipboard. Enter it in your browser to approve access.';
            } catch (error) {
                this.codeHint.text = 'Enter the code in your browser to approve access.';
            }
        } else {
            this.codeHint.text = 'Approve access in your browser to connect Google Drive.';
        }
    }

    _copyAndOpenBrowser(code) {
        this._copyCode(code);
        let opened = false;
        try {
            opened = Gio.AppInfo.launch_default_for_uri(
                this._cloud.verification_uri || VERIFY_URI, null);
        } catch (error) {
            opened = false;
        }
        if (!opened) {
            this.codeHint.text = 'Could not open the browser. Open https://github.com/login/device and enter the code.';
            return;
        }
        this.codeHint.text = 'Code copied to clipboard. Enter it in your browser to approve access.';
    }

    async _onConnectClicked() {
        if (this._destroyed)
            return;
        showMessage(this.clientError, '');
        showMessage(this.loginErrorLabel, '');

        const info = this._providerInfo();
        const isGitHub = this._cloudProvider === 'github';

        const clientId = this.clientIdEntry.text.trim();
        if (!clientId) {
            showMessage(this.clientError, `Enter your ${info.clientIdHint}.`);
            return;
        }

        let clientSecret = '';
        if (!isGitHub) {
            clientSecret = this.clientSecretEntry.text;
            if (!clientSecret) {
                showMessage(this.clientError, 'Enter your Google OAuth client secret.');
                return;
            }
        }

        this._loginActionPending = true;
        this._lastOpenedCode = '';
        this._lastOpenedGoogleUri = '';
        this._applyState();

        let res = null;
        try {
            res = await this.ctx.mutate(
                'StartCloudLogin',
                new GLib.Variant('(sss)', [this._cloudProvider, clientId, clientSecret])
            );
        } catch (error) {
            res = null;
        }
        if (this._destroyed)
            return;

        // Never keep the secret in the field after a login attempt.
        this._clearClientSecret();

        if (!res || !res.ok) {
            this._loginActionPending = false;
            this._applyState();
            showMessage(this.clientError, formatError(res, `Could not start ${info.label} sign-in.`));
            return;
        }

        // A snapshot normally arrives through mutate() or StateChanged. If the
        // service returned only ok, keep showing the starting state until then.
        this._applyState();
    }

    async _onCancelLogin() {
        if (this._destroyed)
            return;
        const info = this._providerInfo();
        showMessage(this.loginErrorLabel, '');
        setEnabled(this.cancelLoginBtn, false);
        let res = null;
        try {
            res = await this.ctx.mutate(
                'CancelCloudLogin',
                new GLib.Variant('(s)', [this._cloudProvider])
            );
        } catch (error) {
            res = null;
        }
        if (this._destroyed)
            return;
        setEnabled(this.cancelLoginBtn, true);
        if (!res || !res.ok) {
            showMessage(this.loginErrorLabel, formatError(res, `Could not cancel ${info.label} sign-in.`));
            return;
        }
        this._lastOpenedCode = '';
        this._lastOpenedGoogleUri = '';
        this._applyState();
    }

    async _onCreateRepoClicked() {
        if (this._destroyed)
            return;
        if (this._cloudProvider !== 'github')
            return;
        showMessage(this.repoLocalError, '');
        const name = this.repoNameEntry.text.trim();
        if (!name) {
            showMessage(this.repoLocalError, 'Enter a repository name.');
            return;
        }

        this._repoActionPending = true;
        this._applyState();

        let res = null;
        try {
            res = await this.ctx.mutate('CreateOrConnectRepo', new GLib.Variant('(s)', [name]));
        } catch (error) {
            res = null;
        }
        if (this._destroyed)
            return;

        if (!res || !res.ok) {
            this._repoActionPending = false;
            this._applyState();
            showMessage(this.repoLocalError, formatError(res, 'Could not create or connect this repository.'));
            return;
        }
        this._applyState();
    }

    async _onSyncNowClicked() {
        if (this._destroyed)
            return;
        showMessage(this.repoLocalError, '');
        setEnabled(this.syncNowBtn, false);

        let res = null;
        try {
            res = await this.ctx.mutate('SyncNow', null);
        } catch (error) {
            res = null;
        }
        if (this._destroyed)
            return;
        setEnabled(this.syncNowBtn, true);
        if (!res || !res.ok) {
            showMessage(this.repoLocalError, formatError(res, 'Could not start a sync.'));
            return;
        }
    }

    _confirmDisconnect() {
        if (this._destroyed)
            return;

        const info = this._providerInfo();
        const token = ++this._disconnectToken;
        const errorLabel = wrapLabel('', 'tt-error', 400);
        errorLabel.hide();

        const text = wrapLabel(
            `Disconnect ${info.label}? Local time data stays on this computer. Automatic backup stops. Sign in again to reconnect.`,
            'tt-body',
            400
        );

        const cancelBtn = button('Cancel', {
            onClicked: () => {
                if (this._disconnectToken === token) {
                    this._disconnectToken++;
                    this.ctx.overlay.closeDialog(false);
                }
            },
        });

        const disconnectBtn = button('Disconnect', {
            styleClass: 'tt-btn tt-danger',
            onClicked: async () => {
                if (this._destroyed || this._disconnectToken !== token)
                    return;
                showMessage(errorLabel, '');
                setEnabled(disconnectBtn, false);

                let res = null;
                try {
                    res = await this.ctx.mutate(
                        'DisconnectCloud',
                        new GLib.Variant('(s)', [this._cloudProvider])
                    );
                } catch (error) {
                    res = null;
                }
                if (this._destroyed || this._disconnectToken !== token)
                    return;

                if (!res || !res.ok) {
                    setEnabled(disconnectBtn, true);
                    showMessage(errorLabel, formatError(res, `Could not disconnect ${info.label}.`));
                    return;
                }

                this._disconnectToken++;
                this.ctx.overlay.closeDialog(false);
                this._clientIdTouched = false;
                this._clientSecretTouched = false;
                this._repoNameTouched = false;
                this._loginActionPending = false;
                this._repoActionPending = false;
                this._lastOpenedCode = '';
                this._lastOpenedGoogleUri = '';
                this._clearClientSecret();
                this._setRepoNameText(DEFAULT_REPO_NAME);
                showMessage(this.clientError, '');
                showMessage(this.repoLocalError, '');
                this._prefillClientId();
                this._applyState();
            },
        });

        const actions = hbox('tt-dialog-actions', [spacer(true), cancelBtn, disconnectBtn], {
            x_expand: true,
        });

        const card = vbox('tt-dialog', [
            label(`Disconnect ${info.label}?`, 'tt-dialog-title'),
            text,
            errorLabel,
            actions,
        ], {width: 440});

        this.ctx.overlay.openDialog(card, {
            onClose: () => {
                this._disconnectToken++;
            },
        });
    }

    destroy() {
        if (this._destroyed)
            return;
        this._destroyed = true;
        this._disconnectToken++;
        this._snapshot = null;
        this._cloud = {};
        this._github = {};
        this._googleDrive = {};
        this._sync = {};
        this.ctx = null;
    }
}
