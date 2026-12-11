from __future__ import annotations
import hashlib
import json
import sqlite3
import uuid
from collections.abc import Mapping
from typing import Any
from ..engine.battle import BattleEngine
from ..engine.daily import consume as consume_action
from ..engine.daily import pass_day, remaining as remaining_actions, status_line as daily_status_line, used_today
from ..engine.campaign import (difficulty_is_unlocked, encounter_refs_for_difficulty, extra_encounters_for_difficulty, prior_case_clue_summary, settle_profile)
from ..engine.ghost_control import capture_probability, resolve_owned_ghost_entry
from ..engine.models import (ActionResult, ButtonSpec, GameResponse, Identity)
from ..engine.events import (
    apply_event_choice,
    ensure_daily_event,
    skip_daily_event,
    update_campaign_event_receipt,
)
from ..engine.party import (build_party_run_state, complete_exploration_action, current_explorer, eligible_settlement_profiles, living_profile_ids, party_defeated, record_effective_action, remaining_battle_actors)
from ..engine.recovery import DEFAULT_CONFIG, action_cap, apply_rest_recovery, attempt_deadlock
from ..engine.story import (apply_dialogue_choice, apply_investigation_choice, dialogue_view, investigation_approach, investigation_view, missing_objectives, trigger_location_events)
from ..storage.repository import GameRepository

class PartyRunService:
    def __init__(self, repository: GameRepository, registry: Any):
        self.repository = repository
        self.registry = registry
        self.engine = BattleEngine(registry, DEFAULT_CONFIG)

    def mode_button(self, identity: Identity, domain: dict[str, Any], pack_id: str, version: str, difficulty: str='normal') -> ButtonSpec:
        action_id = f'prompt:party:{'hard' if difficulty == 'hard' else 'normal'}'
        label = ('困难' if difficulty == 'hard' else '普通') + '·团队'
        command = f'/鬼域 开局 {domain.get('name', '七中学校')} 团队 {'困难' if difficulty == 'hard' else '普通'}'
        return ButtonSpec(label, action_id, input_command=command)

    def create(self, identity: Identity, action_id: str) -> ActionResult:
        def create_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            active = self.repository.active_run_in(connection, identity)
            if active:
                return ActionResult(False, '你已有进行中的副本；请回原群继续或先结束当前副本。', {'run': active})
            profile, _created = self.repository.ensure_profile_in(connection, identity)
            domain = self.registry.get('domains', str(payload['domain_id']), str(payload['pack_id']), str(payload['pack_version']))
            difficulty = str(payload.get('difficulty', 'normal'))
            if not domain or not difficulty_is_unlocked(profile['payload'], domain.data, difficulty):
                return ActionResult(False, f'团队委托难度 `{difficulty}` 尚未解锁或内容不存在。')
            run = self.repository.create_run_in(connection, identity, profile['profile_id'], 'party', payload['domain_id'], payload['pack_id'], payload['pack_version'], 'lobby', {'difficulty': difficulty, 'selected_ghosts': {}})
            return ActionResult(
                True,
                f'团队大厅已建立，邀请码 {run["invite_code"]}。队员 1/4，准备 0/1。'
                f'还需至少 1 名队员，在本群发送 `/鬼域 加入 {run["invite_code"]}`；'
                '达到 2 人后全员准备，再由队长开始。',
                {'run': run},
            )

        return self.repository.perform_action(identity, action_id, 'create_party', create_in)

    def join(self, identity: Identity, invite_code: str='') -> ActionResult:
        if not self.repository.get_profile(identity):
            return ActionResult(False, '请先发送 `/鬼域 开始` 完成总部建档，再加入团队副本。')
        lobbies = self.repository.find_group_lobbies(identity.group_id, identity.adapter_id, invite_code)
        if not lobbies:
            return ActionResult(False, '本群没有匹配的邀请码的待组队大厅。')
        if not invite_code:
            if len(lobbies) > 1:
                codes = ', '.join((run['invite_code'] for run in lobbies))
                return ActionResult(False, f'本群有多个大厅，请指定邀请码：`/鬼域 加入 <邀请码>`（{codes}）。')
        run = lobbies[0]
        action_id = self.repository.issue_action(identity, 'join_party', {'run_id': run['run_id'], 'expected_version': run['version']})
        return self.join_action(identity, action_id)

    def join_action(self, identity: Identity, action_id: str) -> ActionResult:
        def join_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            run = self.repository.run_snapshot_in(connection, str(payload.get('run_id', '')))
            profile = self.repository.profile_in(connection, identity)
            if not run or not profile:
                return ActionResult(False, '团队大厅或个人档案不存在。')
            if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
                return ActionResult(False, '只能加入同一机器人适配器、同一群聊中的团队大厅。')
            if run['version'] != payload.get('expected_version') or run['status'] != 'lobby':
                return ActionResult(False, '团队大厅已变化或已开始，请重新查看。')
            if self.repository.active_run_in(connection, identity):
                return ActionResult(False, '你已有进行中的副本，不能同时加入另一局。')
            if run['member_count'] >= 4:
                return ActionResult(False, '团队已满（最多 4 人）。')
            connection.execute("INSERT INTO run_members(run_id, profile_id, adapter_id, user_id, role, is_ready, is_active, joined_at) VALUES (?, ?, ?, ?, 'member', 0, 1, strftime('%s','now'))", (run['run_id'], profile['profile_id'], identity.adapter_id, identity.user_id))
            connection.execute("UPDATE runs SET version = version + 1, updated_at = strftime('%s','now') WHERE run_id = ?", (run['run_id'],))
            snapshot = self.repository.run_snapshot_in(connection, run['run_id'])
            missing = max(0, 2 - int(snapshot['member_count']))
            next_step = (
                f'还需 {missing} 名队员才能开局。'
                if missing
                else '队伍达到开局人数，所有队员发送 `/鬼域 准备` 后由队长开始。'
            )
            return ActionResult(
                True,
                f'已加入团队（{snapshot["member_count"]}/4），准备 {snapshot["ready_count"]}/{snapshot["member_count"]}。'
                f'{next_step}',
                {'run': snapshot},
            )

        return self.repository.perform_action(identity, action_id, 'join_party', join_in)

    def ready(self, identity: Identity) -> ActionResult:
        run = self.repository.get_active_run(identity)
        if not run or run['kind'] != 'party':
            return ActionResult(False, '你当前没有待准备的团队大厅。')
        action_id = self.repository.issue_action(identity, 'ready_party', {'run_id': run['run_id'], 'expected_version': run['version']})
        return self.mark_ready(identity, action_id)

    def mark_ready(self, identity: Identity, action_id: str) -> ActionResult:
        def ready_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            run = self._member_run(connection, identity, payload)
            if isinstance(run, ActionResult):
                return run
            if run['kind'] != 'party' or run['status'] != 'lobby':
                return ActionResult(False, '只有待组队大厅可以准备。')
            connection.execute('UPDATE run_members SET is_ready = 1 WHERE run_id = ? AND adapter_id = ? AND user_id = ? AND is_active = 1', (run['run_id'], identity.adapter_id, identity.user_id))
            connection.execute("UPDATE runs SET version = version + 1, updated_at = strftime('%s','now') WHERE run_id = ?", (run['run_id'],))
            snapshot = self.repository.run_snapshot_in(connection, run['run_id'])
            missing = max(0, 2 - int(snapshot['member_count']))
            if missing:
                next_step = f'还需 {missing} 名队员加入后才能开始。'
            elif snapshot['ready_count'] == snapshot['member_count']:
                next_step = '全员已准备，队长现在可以发送 `/鬼域 开始任务`。'
            else:
                next_step = '等待其他队员发送 `/鬼域 准备`。'
            return ActionResult(
                True,
                f'已准备（{snapshot["ready_count"]}/{snapshot["member_count"]}）。{next_step}',
                {'run': snapshot},
            )

        return self.repository.perform_action(identity, action_id, 'ready_party', ready_in)

    def start(self, identity: Identity) -> ActionResult:
        run = self.repository.get_active_run(identity)
        if not run or run['kind'] != 'party':
            return ActionResult(False, '你当前没有可开始的团队大厅。')
        action_id = self.repository.issue_action(identity, 'start_party', {'run_id': run['run_id'], 'expected_version': run['version']})
        return self.start_action(identity, action_id)

    def start_action(self, identity: Identity, action_id: str) -> ActionResult:
        def start_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            run = self._member_run(connection, identity, payload)
            if isinstance(run, ActionResult):
                return run
            profile = self.repository.profile_in(connection, identity)
            if run['kind'] != 'party' or run['status'] != 'lobby':
                return ActionResult(False, '团队大厅已开始或已结束。')
            if not profile or run['leader_profile_id'] != profile['profile_id']:
                return ActionResult(False, '只有队长可以开始团队副本。')
            if not 2 <= run['member_count'] <= 4:
                missing = max(0, 2 - int(run['member_count']))
                return ActionResult(
                    False,
                    f'当前 {run["member_count"]}/4 人，至少需要 2 人。'
                    f'还需 {missing} 人加入，邀请码 {run["invite_code"]}。',
                )
            if run['ready_count'] != run['member_count']:
                return ActionResult(
                    False,
                    f'当前准备 {run["ready_count"]}/{run["member_count"]}。'
                    '请等待所有队员发送 `/鬼域 准备` 后再开始。',
                )
            rows = connection.execute('SELECT p.* FROM run_members m JOIN profiles p ON p.profile_id = m.profile_id WHERE m.run_id = ? AND m.is_active = 1 ORDER BY m.joined_at, m.user_id', (run['run_id'],)).fetchall()
            profiles = []
            for row in rows:
                member = self.repository._profile_dict(row)
                member_payload = dict(member['payload'])
                self.repository.restore_ghost_recovery_from_history_in(
                    connection, str(member['profile_id']), member_payload
                )
                member['payload'] = member_payload
                member['pack_id'] = run['pack_id']
                member['pack_version'] = run['pack_version']
                profiles.append(member)
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            if not domain:
                return ActionResult(False, '团队副本内容版本无法读取。')
            difficulty = str(run.get('state', {}).get('difficulty', 'normal'))
            if any((not difficulty_is_unlocked(member['payload'], domain.data, difficulty) for member in profiles)):
                return ActionResult(False, f'所有队员都必须先解锁 `{difficulty}` 难度才能开始。')
            try:
                selections = run.get('state', {}).get('selected_ghosts', {})
                state = build_party_run_state(profiles, domain.data, self.registry, run['leader_profile_id'], selections, difficulty)
            except (KeyError, TypeError, ValueError) as error:
                return ActionResult(False, f'团队副本无法启动：{error}')
            first_node_id = str(state['route']['node_ids'][state['route']['node_index']])
            story_text = '\n'.join(
                trigger_location_events(
                    self._stories(run), state, str(run['leader_profile_id']), first_node_id
                )
            )
            prior_clue_texts = []
            seen_prior_clues: set[str] = set()
            for member in profiles:
                member_payload = member.get('payload', {})
                member_user_id = str(member.get('user_id', ''))
                shared_case_history = [
                    case
                    for case in member_payload.get('case_history', [])
                    if isinstance(case, Mapping)
                    and (
                        case.get('mode') == 'party'
                        or (
                            not case.get('mode')
                            and len(case.get('party_members', []) or []) > 1
                        )
                    )
                    and member_user_id in {
                        str(user_id) for user_id in case.get('party_members', [])
                    }
                ]
                prior_clues = prior_case_clue_summary(
                    {**member_payload, 'case_history': shared_case_history},
                    domain.data,
                    self.registry,
                )
                if prior_clues and prior_clues not in seen_prior_clues:
                    seen_prior_clues.add(prior_clues)
                    prior_clue_texts.append(prior_clues)
            self.repository.save_run_state_in(connection, run['run_id'], run['version'], state, 'active')
            message = '队员名单已锁定，团队副本启动。共享地点与敌鬼状态，个人 HP、SAN、补给和驭鬼归各自队员。'
            if story_text:
                message = f'{message}\n{story_text}'
            if prior_clue_texts:
                message += '\n' + '\n'.join(prior_clue_texts)
            return ActionResult(True, message, {'run_id': run['run_id']})

        return self.repository.perform_action(identity, action_id, 'start_party', start_in)

    def select_ghost(self, identity: Identity, ghost_name: str) -> ActionResult:
        run = self.repository.get_active_run(identity)
        profile = self.repository.get_profile(identity)
        if not run or run['kind'] != 'party' or run['status'] != 'lobby' or not profile:
            return ActionResult(False, '只有待组队大厅中的队员可以选择出战驭鬼。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return ActionResult(False, '只能在副本发起群选择出战驭鬼。')
        payload = profile['payload']
        pack_id = run['pack_id']
        version = run['pack_version']
        raw = ghost_name.strip()
        remove = raw.startswith('移除 ')
        needle = raw[3:].strip().casefold() if remove else raw.casefold()
        entry = None
        for owned_id in payload.get('owned_ghost_ids', []):
            candidate = resolve_owned_ghost_entry(self.registry, payload, str(owned_id), pack_id, version)
            if candidate and (str(owned_id).casefold() == needle or str(candidate.data.get('name', '')).casefold() == needle):
                entry = candidate
                break
        if not entry:
            return ActionResult(False, '只能选择个人档案中已拥有且内容版本可用的驭鬼。')
        action_id = self.repository.issue_action(identity, 'select_party_ghost', {'run_id': run['run_id'], 'expected_version': run['version'], 'ghost_id': entry.data['id'], 'remove': remove, 'source_pack_id': entry.pack_id, 'source_pack_version': entry.version})

        def select_in(connection: sqlite3.Connection, action_payload: dict[str, Any]) -> ActionResult:
            current = self.repository.run_snapshot_in(connection, str(action_payload.get('run_id', '')))
            member = self.repository.profile_in(connection, identity)
            if not current or not member or current['kind'] != 'party' or current['status'] != 'lobby':
                return ActionResult(False, '团队大厅已开始或已结束。')
            if current['adapter_id'] != identity.adapter_id or current['group_id'] != identity.group_id:
                return ActionResult(False, '只能在发起群选择出战驭鬼。')
            if current['version'] != action_payload.get('expected_version'):
                return ActionResult(False, '团队大厅状态已变化，请重新选择。')
            active_member = connection.execute('SELECT 1 FROM run_members WHERE run_id = ? AND profile_id = ? AND is_active = 1', (current['run_id'], member['profile_id'])).fetchone()
            if not active_member:
                return ActionResult(False, '你不是当前大厅的有效队员。')
            ghost_id = str(action_payload['ghost_id'])
            if ghost_id not in member['payload'].get('owned_ghost_ids', []):
                return ActionResult(False, '这只鬼不属于你的个人档案。')
            state = current.get('state', {})
            selections = state.setdefault('selected_ghosts', {})
            current_selection = selections.get(member['profile_id'])
            selected = [str(current_selection)] if isinstance(current_selection, str) else [str(item) for item in (current_selection or [])]
            selected = list(dict.fromkeys(selected))
            slots = max(1, min(6, int(member['payload'].get('max_ghost_slots', 2))))
            if action_payload.get('remove'):
                if ghost_id not in selected:
                    return ActionResult(False, '这只鬼不在你的团队出战名单中。')
                if len(selected) <= 1:
                    return ActionResult(False, '团队出战至少保留一只驭鬼。')
                selected.remove(ghost_id)
                message = f'已从团队出战名单移除【{entry.data["name"]}】。'
            else:
                if ghost_id in selected:
                    return ActionResult(False, f'【{entry.data["name"]}】已经在团队出战名单中。')
                if len(selected) >= slots:
                    return ActionResult(False, f'团队编队槽位已满（{len(selected)}/{slots}）。')
                selected.append(ghost_id)
                message = f'已加入团队出战名单【{entry.data["name"]}】（{len(selected)}/{slots}）。'
            selections[member['profile_id']] = selected
            refs = member['payload'].get('owned_ghost_refs')
            if not isinstance(refs, dict):
                refs = {}
            refs.setdefault(ghost_id, {'pack_id': action_payload['source_pack_id'], 'pack_version': action_payload['source_pack_version']})
            member['payload']['owned_ghost_refs'] = refs
            self.repository.save_profile_payload_in(connection, member['profile_id'], member['payload'])
            connection.execute('UPDATE run_members SET is_ready = 0 WHERE run_id = ? AND profile_id = ?', (current['run_id'], member['profile_id']))
            self.repository.save_run_state_in(connection, current['run_id'], current['version'], state)
            return ActionResult(True, message + ' 请重新准备。', {'selected_ghost_ids': selected})

        return self.repository.perform_action(identity, action_id, 'select_party_ghost', select_in)

    def confirmation_button(self, identity: Identity, run: dict[str, Any]) -> ButtonSpec:
        profile = self.repository.get_profile(identity)
        is_leader = bool(profile and run['leader_profile_id'] == profile['profile_id'])
        if is_leader:
            action = 'confirm_abandon_party'
            label = '确认解散并放弃团队副本'
        else:
            action = 'confirm_leave_party'
            label = '确认离开团队'
        action_id = self.repository.issue_action(identity, action, {'run_id': run['run_id'], 'expected_version': run['version']})
        command = '/鬼域 放弃' if is_leader else '/鬼域 离队'
        return ButtonSpec(label, action_id, input_command=command)

    def confirm_leave(self, identity: Identity, action_id: str) -> ActionResult:
        def leave_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            run = self._member_run(connection, identity, payload)
            if isinstance(run, ActionResult):
                return run
            profile = self.repository.profile_in(connection, identity)
            if run['kind'] != 'party':
                return ActionResult(False, '这不是团队副本。')
            if run['status'] != 'lobby':
                return ActionResult(False, '团队副本开始后不能离队。')
            if profile and run['leader_profile_id'] == profile['profile_id']:
                return ActionResult(False, '队长不能单独离队；请确认解散团队副本。')
            connection.execute('UPDATE run_members SET is_active = 0 WHERE run_id = ? AND adapter_id = ? AND user_id = ?', (run['run_id'], identity.adapter_id, identity.user_id))
            connection.execute("UPDATE runs SET version = version + 1, updated_at = strftime('%s','now') WHERE run_id = ?", (run['run_id'],))
            remaining = connection.execute('SELECT COUNT(*) FROM run_members WHERE run_id = ? AND is_active = 1', (run['run_id'],)).fetchone()[0]
            if remaining == 0:
                connection.execute("UPDATE runs SET status = 'ended', version = version + 1 WHERE run_id = ?", (run['run_id'],))
            return ActionResult(True, '你已离开团队副本；其他队员的 Run 不受影响。')

        return self.repository.perform_action(identity, action_id, 'confirm_leave_party', leave_in)

    def confirm_abandon(self, identity: Identity, action_id: str) -> ActionResult:
        def abandon_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            run = self._member_run(connection, identity, payload)
            if isinstance(run, ActionResult):
                return run
            profile = self.repository.profile_in(connection, identity)
            if run['kind'] != 'party' or not profile or run['leader_profile_id'] != profile['profile_id']:
                return ActionResult(False, '只有团队队长可以解散并放弃该副本。')
            if run['status'] != 'lobby':
                return ActionResult(False, '团队副本开始后不能解散放弃。')
            connection.execute("UPDATE runs SET status = 'abandoned', version = version + 1, updated_at = strftime('%s','now') WHERE run_id = ?", (run['run_id'],))
            connection.execute('UPDATE run_members SET is_active = 0 WHERE run_id = ?', (run['run_id'],))
            return ActionResult(True, '团队副本已解散；所有成员的永久档案保留。')

        return self.repository.perform_action(identity, action_id, 'confirm_abandon_party', abandon_in)

    def issue_confirmation(self, identity: Identity) -> tuple[dict[str, Any], ButtonSpec] | None:
        run = self.repository.get_active_run(identity)
        if not run:
            return
        button = self.confirmation_button(identity, run)
        return run, button

    def _member_run(self, connection: sqlite3.Connection, identity: Identity, payload: dict[str, Any]) -> dict[str, Any] | ActionResult:
        run = self.repository.run_snapshot_in(connection, str(payload.get('run_id', '')))
        if not run:
            return ActionResult(False, '副本不存在。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return ActionResult(False, '只能在发起副本的群聊中操作。')
        if run['version'] != payload.get('expected_version'):
            return ActionResult(False, '副本状态已变化，请重新查看后再操作。')
        profile = self.repository.profile_in(connection, identity)
        if profile:
            if not any((member['profile_id'] == profile['profile_id'] and member['is_active'] for member in run['members'])):
                return ActionResult(False, '你不是当前副本的有效成员。')
        if run['status'] not in {'lobby', 'active'}:
            return ActionResult(False, '副本已经结束。')
        return run

    def perform_text_action(self, identity: Identity, action: dict[str, Any]) -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run:
            return GameResponse('你当前没有进行中的团队副本。')
        if run['kind'] != 'party':
            return GameResponse('当前不是团队副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群继续：群号 {run['group_id']}。')
        action_id = hashlib.sha256(f'{identity.adapter_id}:{identity.user_id}:{identity.group_id}:{identity.message_id or uuid.uuid4().hex}'.encode()).hexdigest()
        self.repository.issue_action(identity, 'party_action', {'run_id': run['run_id'], 'expected_version': run['version'], 'action': action}, action_id=action_id)
        return self.perform_action(identity, action_id)

    def button_action(self, identity: Identity, action_id: str) -> GameResponse:
        return self.perform_action(identity, action_id)

    def perform_action(self, identity: Identity, action_id: str) -> GameResponse:
        result = self.repository.perform_action(identity, action_id, 'party_action', (lambda connection, payload: self._apply_party_action(connection, identity, payload)))
        suffix = '（此操作已处理，未重复结算。）' if result.replayed else ''
        return self.response_after_action(identity, result.message + suffix)

    def rest_confirmation(self, identity: Identity) -> GameResponse:
        """Show team-wide rest costs and require a separate confirmation command.

        Args:
            identity: Team member requesting the rest preview.

        Returns:
            A per-member rest impact summary with a confirmation prompt, or a
            list of living members who still have actions to spend.
        """
        run = self.repository.get_active_run(identity)
        if not run or run['kind'] != 'party':
            return GameResponse('当前没有进行中的团队副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群休息：群号 {run["group_id"]}。')
        profile = self.repository.get_profile(identity)
        if not profile or not any(
            member['profile_id'] == profile['profile_id'] and member['is_active']
            for member in run['members']
        ):
            return GameResponse('你不是当前团队副本的有效成员。')

        state = run['state']
        unfinished = []
        member_impacts = []
        living_count = 0
        for member in run['members']:
            if not member['is_active']:
                continue
            profile_identity = Identity(
                identity.adapter_id,
                identity.adapter_name,
                str(member['user_id']),
                identity.group_id,
            )
            member_profile = self.repository.get_profile(profile_identity)
            if not member_profile:
                continue
            profile_id = str(member['profile_id'])
            player = state.get('players', {}).get(profile_id, {})
            alive = bool(player.get('alive', int(player.get('hp', 0)) > 0)) and int(
                player.get('hp', 0)
            ) > 0
            owned_units = [
                unit for unit in state.get('ghost_units', [])
                if unit.get('side') == 'friendly'
                and unit.get('owner_profile_id') == profile_id
                and not unit.get('rebelled')
            ]
            all_deadlocked = bool(owned_units) and all(
                unit.get('deadlocked') for unit in owned_units
            )
            payload = member_profile['payload']
            remaining = remaining_actions(payload, len(owned_units), all_deadlocked)
            cap = action_cap(len(owned_units), all_deadlocked)
            name = str(player.get('user_id', member['user_id']))
            if alive:
                living_count += 1
                can_continue = (
                    remaining > 0
                    if state.get('phase') != 'battle'
                    else remaining_battle_actors(state, profile_id, remaining) > 0
                )
                if can_continue:
                    unfinished.append(f'{name}（还剩 {remaining} 次行动）')

            ghost_impacts = []
            projected_collapse = False
            for unit in owned_units:
                recovery = int(unit.get('recovery', 0))
                status = unit.get('status', {})
                if projected_collapse:
                    effect = '本日不再结算（队员已先失控）'
                elif unit.get('deadlocked') or unit.get('recovery_frozen'):
                    effect = '复苏不变（已死机或冻结）'
                elif int(status.get('recovery_suppressed', 0)) > 0:
                    effect = '本日复苏不变（受到压制）'
                else:
                    threshold = DEFAULT_CONFIG.collapse_threshold
                    next_recovery = min(threshold, recovery + 1)
                    effect = f'复苏 {recovery}→{next_recovery}/{threshold}'
                    if next_recovery >= threshold:
                        effect += '，将触发复苏失控'
                        projected_collapse = True
                ghost_impacts.append(f'{unit.get("name", "驭鬼")} {effect}')
            if not ghost_impacts:
                ghost_impacts.append('没有会增加复苏值的驭鬼')
            projected_action_cap = action_cap(0, False) if projected_collapse else cap
            member_impacts.append(
                f'{name}：{"；".join(ghost_impacts)}；寿命 -1 天；'
                f'行动重置到 0/{projected_action_cap}'
            )

        if living_count == 0:
            return GameResponse('没有存活队员可以发起休息。')
        if unfinished:
            return GameResponse(
                '暂不能过日；以下存活队员尚有今日行动：'
                + '、'.join(unfinished)
                + '。全队存活队员行动用尽后，再发送 `/鬼域 休息` 查看过日代价。'
            )

        message = (
            '休息将推进游戏日一天。各队员预计影响如下。\n'
            + '\n'.join(member_impacts)
            + '\n若确认，请发送 `/鬼域 休息 确认`。'
        )
        button = ButtonSpec(
            '确认休息过日',
            'prompt:party:rest-confirm',
            input_command='/鬼域 休息 确认',
        )
        return GameResponse(message, (button,))

    @staticmethod
    def _captain_id(state: Mapping[str, Any], run: Mapping[str, Any]) -> str:
        '''队长阵亡或失能时，指挥权自动移交给第一位存活队员。'''

        leader_id = str(run.get('leader_profile_id', ''))
        players = state.get('players', {})
        leader = players.get(leader_id, {})
        leader_alive = bool(leader.get('alive', int(leader.get('hp', 0)) > 0)) and int(leader.get('hp', 0)) > 0
        if leader_alive and int(leader.get('actions_remaining_today', 1)) > 0:
            return leader_id
        for profile_id, player in players.items():
            if not bool(player.get('alive', int(player.get('hp', 0)) > 0)):
                continue
            if int(player.get('hp', 0)) > 0 and int(player.get('actions_remaining_today', 1)) > 0:
                return str(profile_id)
        if leader_alive:
            return leader_id
        for profile_id, player in players.items():
            if bool(player.get('alive', int(player.get('hp', 0)) > 0)) and int(player.get('hp', 0)) > 0:
                return str(profile_id)
        return leader_id

    def _captain_id_in(
        self,
        connection: sqlite3.Connection,
        state: Mapping[str, Any],
        run: Mapping[str, Any],
    ) -> str:
        rows = connection.execute(
            'SELECT p.* FROM run_members m JOIN profiles p ON p.profile_id = m.profile_id '
            'WHERE m.run_id = ? AND m.is_active = 1 ORDER BY m.joined_at, m.user_id',
            (run['run_id'],),
        ).fetchall()
        living: list[str] = []
        available: list[str] = []
        leader_id = str(run.get('leader_profile_id', ''))
        for row in rows:
            member = self.repository._profile_dict(row)
            profile_id = str(member['profile_id'])
            player = state.get('players', {}).get(profile_id, {})
            if not player.get('alive', int(player.get('hp', 0)) > 0) or int(
                player.get('hp', 0)
            ) <= 0:
                continue
            living.append(profile_id)
            units = [
                unit for unit in state.get('ghost_units', [])
                if unit.get('side') == 'friendly'
                and unit.get('owner_profile_id') == profile_id
                and not unit.get('rebelled')
            ]
            all_deadlocked = bool(units) and all(
                unit.get('deadlocked') for unit in units
            )
            if remaining_actions(member['payload'], len(units), all_deadlocked) > 0:
                available.append(profile_id)
        if leader_id in available:
            return leader_id
        if available:
            return available[0]
        if leader_id in living:
            return leader_id
        return living[0] if living else leader_id

    def _member_remaining_actions(
        self,
        run: Mapping[str, Any],
        state: Mapping[str, Any],
        member: Mapping[str, Any],
    ) -> int:
        profile_id = str(member.get('profile_id', ''))
        identity = Identity(
            str(run.get('adapter_id', '')),
            'aiocqhttp',
            str(member.get('user_id', '')),
            str(run.get('group_id', '')),
        )
        profile = self.repository.get_profile(identity)
        if not profile:
            return 0
        units = [
            unit for unit in state.get('ghost_units', [])
            if unit.get('side') == 'friendly'
            and unit.get('owner_profile_id') == profile_id
            and not unit.get('rebelled')
        ]
        all_deadlocked = bool(units) and all(
            unit.get('deadlocked') for unit in units
        )
        return remaining_actions(
            profile['payload'], len(units), all_deadlocked
        )

    def _captain_id_for_run(
        self, run: Mapping[str, Any], state: Mapping[str, Any]
    ) -> str:
        members = [member for member in run.get('members', []) if member.get('is_active')]
        living: list[str] = []
        available: list[str] = []
        leader_id = str(run.get('leader_profile_id', ''))
        for member in members:
            profile_id = str(member.get('profile_id', ''))
            player = state.get('players', {}).get(profile_id, {})
            if not player.get('alive', int(player.get('hp', 0)) > 0) or int(
                player.get('hp', 0)
            ) <= 0:
                continue
            living.append(profile_id)
            if self._member_remaining_actions(run, state, member) > 0:
                available.append(profile_id)
        if leader_id in available:
            return leader_id
        if available:
            return available[0]
        if leader_id in living:
            return leader_id
        return living[0] if living else leader_id

    def _apply_party_action(self, connection: sqlite3.Connection, identity: Identity, payload: dict[str, Any]) -> ActionResult:
        run = self.repository.run_snapshot_in(connection, str(payload.get('run_id', '')))
        profile = self.repository.profile_in(connection, identity)
        if not run or not profile:
            return ActionResult(False, '团队副本或个人档案不存在。')
        if run['kind'] != 'party' or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return ActionResult(False, '只能在发起副本的群操作。')
        if run['status'] != 'active' or run['version'] != payload.get('expected_version'):
            return ActionResult(False, '团队副本状态已变化或已结束，请重新查看。')
        if not any((member['profile_id'] == profile['profile_id'] and member['is_active'] for member in run['members'])):
            return ActionResult(False, '你不是当前团队副本的有效成员。')
        state = run['state']
        action = dict(payload.get('action', {}))
        kind = action.get('type')
        if kind in {'daily_event_choice', 'daily_event_skip'}:
            profile_payload = dict(profile['payload'])
            player = state.get('players', {}).get(profile['profile_id'])
            if state.get('phase') not in {'explore', 'extraction'}:
                return ActionResult(False, '战斗期间不能处理总部简报。')
            if not player or not player.get('alive', int(player.get('hp', 0)) > 0) or int(player.get('hp', 0)) <= 0:
                return ActionResult(False, '你当前无法处理总部简报。')
            event_entry = ensure_daily_event(profile_payload, self.registry, profile['profile_id'])
            if not event_entry:
                return ActionResult(False, '当前没有可用的总部简报。')
            choice = None
            if kind == 'daily_event_choice':
                choice = next((item for item in event_entry.data.get('choices', []) if item.get('id') == action.get('choice_id')), None)
                if not choice or profile_payload.get('daily_event_state', {}).get('resolved'):
                    return ActionResult(False, '今日的总部简报选项不存在或已经处理。')
                cost = int(choice.get('cost', 1))
            elif profile_payload.get('daily_event_state', {}).get('resolved'):
                return ActionResult(False, '今日的总部简报已经处理。')
            else:
                cost = 0
            owned_units = [
                unit for unit in state.get('ghost_units', [])
                if unit.get('side') == 'friendly'
                and unit.get('owner_profile_id') == profile['profile_id']
                and not unit.get('rebelled')
            ]
            all_deadlocked = bool(owned_units) and all(unit.get('deadlocked') for unit in owned_units)
            if kind == 'daily_event_choice':
                allowed, daily_message = consume_action(profile_payload, len(owned_units), all_deadlocked, cost)
                if not allowed:
                    return ActionResult(False, daily_message)
                ok, message, _cost = apply_event_choice(
                    profile_payload, event_entry, str(action.get('choice_id', ''))
                )
            else:
                ok, message = skip_daily_event(profile_payload, event_entry)
            if not ok:
                return ActionResult(False, message)
            if kind == 'daily_event_choice':
                player['actions_taken'] = int(player.get('actions_taken', 0)) + 1
            player['npc_relations'] = dict(profile_payload.get('npc_relations', {}))
            player['campaign_memories'] = list(profile_payload.get('campaign_memories', []))
            player['actions_remaining_today'] = remaining_actions(profile_payload, len(owned_units), all_deadlocked)
            if kind == 'daily_event_choice':
                message += f'\n今日行动已使用 {cost} 次。'
                update_campaign_event_receipt(
                    profile_payload,
                    event_entry,
                    str(action.get('choice_id', '')),
                    message
                    + '\n'
                    + daily_status_line(
                        profile_payload, len(owned_units), all_deadlocked
                    ),
                )
            else:
                update_campaign_event_receipt(
                    profile_payload,
                    event_entry,
                    'skip',
                    message
                    + '\n'
                    + daily_status_line(
                        profile_payload, len(owned_units), all_deadlocked
                    ),
                    outcome='skipped',
                )
            self.repository.save_profile_payload_in(connection, profile['profile_id'], profile_payload)
            self.repository.save_run_state_in(connection, run['run_id'], run['version'], state)
            return ActionResult(True, message, {'run_id': run['run_id']})
        if kind == 'rest':
            player = state.get('players', {}).get(profile['profile_id'])
            if not player:
                return ActionResult(False, '你的个人战斗状态不在当前团队 Run 中。')
            if not player.get('alive', int(player.get('hp', 0)) > 0) or int(player.get('hp', 0)) <= 0:
                return ActionResult(False, '你已死亡，不能发起团队休息。')
            result = self._rest_team_day(connection, run, state)
            if not result.ok:
                return result
            terminal = str(result.payload.get('terminal', '')) or None
            if terminal:
                settlements = self._settle_party(connection, run, state, terminal)
                message = result.message + self._party_recap(run, state, terminal, settlements)
            else:
                self.repository.save_run_state_in(connection, run['run_id'], run['version'], state)
                message = result.message
            return ActionResult(True, message, {'run_id': run['run_id'], 'terminal': terminal or ''})

        battle = state.get('battle') or {}
        battle_actor_id = str(battle.get('current_actor_id', ''))
        if state.get('phase') == 'battle' and battle_actor_id.startswith('player:'):
            captain_id = battle_actor_id.split(':', 1)[1]
            member_rows = connection.execute(
                'SELECT p.* FROM run_members m JOIN profiles p ON p.profile_id = m.profile_id '
                'WHERE m.run_id = ? AND m.is_active = 1 ORDER BY m.joined_at, m.user_id',
                (run['run_id'],),
            ).fetchall()
            available_members = []
            captain_actions_left = 0
            for member_row in member_rows:
                member = self.repository._profile_dict(member_row)
                member_id = str(member['profile_id'])
                member_player = state.get('players', {}).get(member_id, {})
                if not member_player.get('alive', int(member_player.get('hp', 0)) > 0) or int(member_player.get('hp', 0)) <= 0:
                    continue
                member_units = [
                    unit for unit in state.get('ghost_units', [])
                    if unit.get('side') == 'friendly'
                    and unit.get('owner_profile_id') == member_id
                    and not unit.get('rebelled')
                ]
                member_all_deadlocked = bool(member_units) and all(unit.get('deadlocked') for unit in member_units)
                left = remaining_actions(member['payload'], len(member_units), member_all_deadlocked)
                if member_id == captain_id:
                    captain_actions_left = left
                elif left > 0:
                    available_members.append((member_id, member_player))
            if captain_actions_left <= 0:
                if not available_members:
                    return ActionResult(False, '全队今日行动已用尽；任一存活队员可发送 `/鬼域 休息` 推进一天。')
                successor_id, successor = available_members[0]
                battle['current_actor_id'] = f'player:{successor_id}'
                self.repository.save_run_state_in(connection, run['run_id'], run['version'], state)
                return ActionResult(
                    True,
                    f'队长今日行动已用尽，绝境选择权转交给 {successor.get("user_id", successor_id)}。'
                    '该队员可使用道具或尝试撤离。',
                    {'run_id': run['run_id'], 'forced_pass': True},
                )

        campaign_payload = dict(profile['payload'])
        owned_units = [unit for unit in state.get('ghost_units', []) if unit.get('side') == 'friendly' if unit.get('owner_profile_id') == profile['profile_id'] if not unit.get('rebelled')]
        all_deadlocked = bool(owned_units) and all((unit.get('deadlocked') for unit in owned_units))
        if state.get('phase') == 'battle' and remaining_actions(campaign_payload, len(owned_units), all_deadlocked) <= 0:
            actor_id = str(state.get('battle', {}).get('current_actor_id', ''))
            actor = next((unit for unit in state.get('ghost_units', []) if unit.get('unit_id') == actor_id), None)
            actor_can_act = (
                actor
                and actor.get('side') == 'friendly'
                and actor.get('owner_profile_id') == profile['profile_id']
                and self.engine._unit_can_act(
                    actor, state.get('battle', {}), state
                )
            )
            if actor_can_act:
                member_rows = connection.execute(
                    'SELECT p.* FROM run_members m JOIN profiles p ON p.profile_id = m.profile_id '
                    'WHERE m.run_id = ? AND m.is_active = 1',
                    (run['run_id'],),
                ).fetchall()
                any_member_actions = False
                for member_row in member_rows:
                    member = self.repository._profile_dict(member_row)
                    member_id = str(member['profile_id'])
                    member_player = state.get('players', {}).get(member_id, {})
                    if not member_player.get('alive', int(member_player.get('hp', 0)) > 0) or int(member_player.get('hp', 0)) <= 0:
                        continue
                    member_units = [
                        unit for unit in state.get('ghost_units', [])
                        if unit.get('side') == 'friendly'
                        and unit.get('owner_profile_id') == member_id
                        and not unit.get('rebelled')
                    ]
                    member_all_deadlocked = bool(member_units) and all(unit.get('deadlocked') for unit in member_units)
                    member_left = remaining_actions(member['payload'], len(member_units), member_all_deadlocked)
                    if remaining_battle_actors(
                        state, member_id, member_left, state.get('battle', {})
                    ) > 0:
                        any_member_actions = True
                        break
                if not any_member_actions:
                    return ActionResult(
                        False,
                        '战斗中已无行动未尽的可指挥驭鬼；发送 `/鬼域 休息` 查看过日代价。',
                    )
                actions_before_skip = int(state.get('players', {}).get(profile['profile_id'], {}).get('actions_taken', 0))
                skipped, skip_message, terminal = self.engine.act(
                    state, profile['profile_id'], {'type': 'skip', 'unit_id': actor_id}
                )
                if not skipped:
                    return ActionResult(False, skip_message)
                state['players'][profile['profile_id']]['actions_taken'] = actions_before_skip
                message = f'你今日行动已用尽，【{actor.get("name", "当前驭鬼")}】无法受命，本轮自动防守。\n{skip_message}'
                if terminal:
                    settlements = self._settle_party(connection, run, state, terminal)
                    message += self._party_recap(run, state, terminal, settlements)
                else:
                    self.repository.save_run_state_in(connection, run['run_id'], run['version'], state)
                return ActionResult(True, message, {'run_id': run['run_id'], 'terminal': terminal or '', 'forced_pass': True})
        action_cost = 1
        if kind == 'backtrack':
            route = state.get('route', {})
            if state.get('phase') not in {'explore', 'extraction'}:
                return ActionResult(False, '战斗期间不能返回地点。')
            if int(route.get('node_index', 0)) <= 0:
                return ActionResult(False, '已经在副本入口，无法继续返回。')
            if state.get('phase') == 'extraction':
                if profile['profile_id'] != self._captain_id_in(connection, state, run):
                    return ActionResult(False, '团队撤离阶段由队长操作返回上一地点。')
            elif current_explorer(state) != profile['profile_id']:
                return ActionResult(False, f'当前由 {self._member_name(state, current_explorer(state))} 探索。')
        if kind == 'deadlock':
            if state.get('phase') not in {'explore', 'battle'}:
                return ActionResult(False, '当前阶段不能尝试死机。')
            if state.get('phase') == 'explore' and current_explorer(state) != profile['profile_id']:
                return ActionResult(False, f'当前由 {self._member_name(state, current_explorer(state))} 探索。')
            action_cost = max(1, int(DEFAULT_CONFIG.deadlock_action_cost))
        player_actions_left = remaining_actions(
            campaign_payload, len(owned_units), all_deadlocked
        )
        if kind == 'investigate_approach':
            if state.get('phase') not in {'explore', 'extraction'} or current_explorer(state) != profile['profile_id']:
                return ActionResult(False, '当前不是你的探索行动，或地点暂时不能调查。')
            approach = investigation_approach(
                self._stories(run), state, profile['profile_id'],
                str(action.get('scene_id', '')), str(action.get('approach_id', '')),
                self._current_location(state),
            )
            if approach is None:
                return ActionResult(False, '调查方式不存在、条件不满足或已经完成。请重新查看当前地点。')
            action_cost = int(approach.get('cost', 1))
        captain_before_action = (
            self._captain_id_in(connection, state, run)
            if kind in {'retreat', 'extract'}
            else ''
        )
        allowed, daily_message = consume_action(campaign_payload, len(owned_units), all_deadlocked, action_cost)
        if not allowed:
            if kind == 'deadlock' and player_actions_left > 0:
                return ActionResult(
                    False,
                    f'死机需要 {action_cost} 次行动；今日还剩 {player_actions_left} 次，未消耗行动或 SAN。',
                )
            if (
                player_actions_left == 0
                and state.get('phase') in {'explore', 'extraction'}
                and current_explorer(state) == profile['profile_id']
            ):
                state['players'][profile['profile_id']]['actions_remaining_today'] = 0
                next_explorer = current_explorer(state)
                if next_explorer:
                    order = state.get('party', {}).get('exploration_order', [])
                    state['party']['exploration_cursor'] = order.index(next_explorer)
                    message = f'你今日行动已用尽，探索轮次移交给 {self._member_name(state, next_explorer)}。'
                else:
                    message = '全队今日行动已用尽，任一存活队员可发送 `/鬼域 休息` 推进一天。'
                self.repository.save_run_state_in(connection, run['run_id'], run['version'], state)
                return ActionResult(True, message, {'run_id': run['run_id'], 'forced_pass': True})
            return ActionResult(False, daily_message)
        self.repository.save_profile_payload_in(connection, profile['profile_id'], campaign_payload)
        player = state.get('players', {}).get(profile['profile_id'])
        if not player:
            return ActionResult(False, '你的个人战斗状态不在当前团队 Run 中。')
        if not player.get('alive', int(player.get('hp', 0)) > 0) or int(player.get('hp', 0)) <= 0:
            return ActionResult(False, '你已死亡，不能继续操作；队伍中的其他成员仍可继续。')
        terminal = None
        backtrack_from_extraction = (
            kind == 'backtrack' and state.get('phase') == 'extraction'
        )
        if kind == 'retreat':
            if state.get('phase') == 'battle' and str(state.get('battle', {}).get('current_actor_id', '')).startswith('player:'):
                ok, message, engine_terminal = self.engine.act(state, profile['profile_id'], action)
                if not ok:
                    return ActionResult(False, message)
                terminal = engine_terminal
                if state.get('phase') == 'dead':
                    terminal = 'defeat'
                elif state.get('phase') == 'retreated':
                    terminal = 'retreated'
            else:
                if profile['profile_id'] != captain_before_action:
                    captain_name = self._member_name(state, captain_before_action)
                    return ActionResult(False, f'当前由 {captain_name}（或队长失能后的接任者）发起团队撤退。')
                state['phase'] = 'retreated'
                player['actions_taken'] = int(player.get('actions_taken', 0)) + 1
                if state.get('battle'):
                    state['battle']['status'] = 'retreated'
                message, terminal = '队长已带领队伍撤退；存活且符合条件的个人成果将分别结算。', 'retreated'
        elif kind == 'extract':
            if profile['profile_id'] != captain_before_action:
                captain_name = self._member_name(state, captain_before_action)
                return ActionResult(False, f'当前由 {captain_name}（或队长失能后的接任者）发起团队撤离。')
            if state.get('phase') != 'extraction':
                return ActionResult(False, '只有到达操场出口后才能安全撤离。')
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            if not domain:
                return ActionResult(False, '当前副本内容版本无法读取。')
            missing = missing_objectives(domain.data, state, profile['profile_id'])
            if missing:
                names = {goal['id']: goal.get('description', goal['id']) for goal in domain.data.get('goals', [])}
                return ActionResult(False, '撤离条件尚未完成：' + '；'.join((names.get(goal_id, goal_id) for goal_id in missing)))
            state['phase'] = 'extracted'
            player['actions_taken'] = int(player.get('actions_taken', 0)) + 1
            message, terminal = '团队成功从七中学校撤离，正在按队员资格结算个人成果。', 'completed'
        elif state.get('phase') == 'battle':
            if kind == 'deadlock':
                actor_id = str(state.get('battle', {}).get('current_actor_id', ''))
                actor = next(
                    (
                        unit for unit in state.get('ghost_units', [])
                        if unit.get('unit_id') == actor_id
                    ),
                    None,
                )
                if (
                    not actor
                    or actor.get('side') != 'friendly'
                    or actor.get('owner_profile_id') != profile['profile_id']
                ):
                    return ActionResult(
                        False,
                        f'只有你当前行动的驭鬼可以发起死机；本次未消耗 '
                        f'{action_cost} 次行动或 {DEFAULT_CONFIG.deadlock_san_cost} SAN。',
                    )
                ok, message = attempt_deadlock(
                    state,
                    profile['profile_id'],
                    str(action.get('target', '')),
                    self.registry,
                    DEFAULT_CONFIG,
                )
                if not ok:
                    message += (
                        f'\n死机失败条件未满足，本次未消耗 '
                        f'{action_cost} 次行动或 {DEFAULT_CONFIG.deadlock_san_cost} SAN。'
                    )
                    return ActionResult(False, message)
                player['actions_taken'] = int(player.get('actions_taken', 0)) + action_cost
                message += (
                    f'\n死机尝试消耗 {action_cost} 次当日行动与 '
                    f'{DEFAULT_CONFIG.deadlock_san_cost} SAN。'
                )
                state['battle']['cursor'] += 1
                continuation = self.engine._advance(state)
                if continuation:
                    message += '\n' + continuation
                if state.get('phase') == 'dead':
                    terminal = 'defeat'
                elif state.get('phase') == 'retreated':
                    terminal = 'retreated'
            else:
                ok, message, engine_terminal = self.engine.act(state, profile['profile_id'], action)
                if not ok:
                    return ActionResult(False, message)
                if state.get('phase') == 'dead':
                    terminal = 'defeat'
                elif state.get('phase') == 'retreated':
                    terminal = 'retreated'
                else:
                    terminal = engine_terminal
        else:
            if state.get('phase') == 'explore' and current_explorer(state) != profile['profile_id']:
                return ActionResult(False, f'当前由 {self._member_name(state, current_explorer(state))} 探索；请等待你的探索行动。')
            if kind == 'forward':
                ok, message = self._forward(state, run, profile['profile_id'])
            elif kind == 'backtrack':
                domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
                if not domain:
                    return ActionResult(False, '当前副本内容版本无法读取。')
                if backtrack_from_extraction:
                    exploration_order = state.get('party', {}).get('exploration_order', [])
                    if profile['profile_id'] not in exploration_order:
                        return ActionResult(False, '队长不在当前团队探索轮转名单中。')
                    state['party']['exploration_cursor'] = exploration_order.index(
                        profile['profile_id']
                    )
                route = state['route']
                route['node_index'] = int(route.get('node_index', 0)) - 1
                state['phase'] = 'explore'
                node = domain.data.get('nodes', [])[route['node_index']]
                state['shared']['environment'] = dict(node.get('environment', {}))
                story_text = '\n'.join(
                    trigger_location_events(self._stories(run), state, profile['profile_id'], str(node['id']))
                )
                ok = True
                message = '\n'.join(
                    part for part in (
                        f'队伍返回到【{node.get("name", node["id"])}】，可以重新调查或交谈。',
                        story_text,
                    ) if part
                )
            elif kind == 'investigate':
                ok, message = self._investigate(state)
            elif kind == 'investigate_approach':
                ok, message = apply_investigation_choice(
                    self._stories(run), state, profile['profile_id'],
                    str(action.get('scene_id', '')), str(action.get('approach_id', '')),
                    self._current_location(state),
                )
            elif kind == 'story_choice':
                character = self.registry.get('characters', str(action.get('character_id', '')), run['pack_id'], run['pack_version'])
                if not character or character.data.get('location_ref') != self._current_location(state):
                    return ActionResult(False, '剧情人物当前不在此地点。')
                ok, message = apply_dialogue_choice(character.data, state, profile['profile_id'], str(action.get('choice_id', '')))
            elif kind == 'deadlock':
                ok, message = attempt_deadlock(
                    state,
                    profile['profile_id'],
                    str(action.get('target', '')),
                    self.registry,
                    DEFAULT_CONFIG,
                )
            else:
                return ActionResult(False, '探索阶段可以前进、调查当前地点或选择对话。')
            if not ok:
                if kind == 'deadlock':
                    message += (
                        f'\n死机失败条件未满足，本次未消耗 '
                        f'{action_cost} 次行动或 {DEFAULT_CONFIG.deadlock_san_cost} SAN。'
                    )
                return ActionResult(False, message)
            if kind == 'deadlock':
                message += (
                    f'\n死机尝试消耗 {action_cost} 次当日行动与 '
                    f'{DEFAULT_CONFIG.deadlock_san_cost} SAN。'
                )
            action_count = action_cost if kind == 'deadlock' else 1
            if not complete_exploration_action(
                state, profile['profile_id'], action_count
            ):
                record_effective_action(state, profile['profile_id'], action_count)
        if state.get('phase') == 'dead':
            terminal = 'defeat'
        current_units = [
            unit for unit in state.get('ghost_units', [])
            if unit.get('side') == 'friendly'
            and unit.get('owner_profile_id') == profile['profile_id']
            and not unit.get('rebelled')
        ]
        current_all_deadlocked = bool(current_units) and all(unit.get('deadlocked') for unit in current_units)
        player['actions_remaining_today'] = remaining_actions(
            campaign_payload, len(current_units), current_all_deadlocked
        )
        if terminal:
            settlements = self._settle_party(connection, run, state, terminal)
            message += self._party_recap(run, state, terminal, settlements)
        else:
            self.repository.save_run_state_in(connection, run['run_id'], run['version'], state)
        return ActionResult(True, message, {'run_id': run['run_id'], 'terminal': terminal or ''})

    def _rest_team_day(
        self,
        connection: sqlite3.Connection,
        run: dict[str, Any],
        state: dict[str, Any],
    ) -> ActionResult:
        rows = connection.execute(
            'SELECT p.* FROM run_members m JOIN profiles p ON p.profile_id = m.profile_id '
            'WHERE m.run_id = ? AND m.is_active = 1',
            (run['run_id'],),
        ).fetchall()
        members = [self.repository._profile_dict(row) for row in rows]
        living_members = []
        unfinished_members = []
        for member in members:
            profile_id = str(member['profile_id'])
            player = state.get('players', {}).get(profile_id, {})
            if not player.get('alive', int(player.get('hp', 0)) > 0) or int(player.get('hp', 0)) <= 0:
                continue
            owned_units = [
                unit
                for unit in state.get('ghost_units', [])
                if unit.get('side') == 'friendly'
                and unit.get('owner_profile_id') == profile_id
                and not unit.get('rebelled')
            ]
            all_deadlocked = bool(owned_units) and all(unit.get('deadlocked') for unit in owned_units)
            left = remaining_actions(member['payload'], len(owned_units), all_deadlocked)
            can_continue = left > 0
            if state.get('phase') == 'battle':
                can_continue = remaining_battle_actors(
                    state, profile_id, left, state.get('battle', {})
                ) > 0
            if can_continue:
                unfinished_members.append(
                    f"{player.get('user_id', profile_id)}（还剩 {left} 次行动）"
                )
            living_members.append(member)

        if unfinished_members:
            return ActionResult(
                False,
                '暂不能休息；以下存活队员尚有今日行动：'
                + '、'.join(unfinished_members)
                + '。全队存活队员行动用尽后，任一存活队员都可发起休息。',
            )

        if not living_members:
            return ActionResult(False, '没有存活队员可以休息。')

        state['days_rested'] = int(state.get('days_rested', 0)) + 1
        member_rest_results = []
        collapsed_members = []
        for member in members:
            profile_id = str(member['profile_id'])
            member_payload = dict(member['payload'])
            pass_day(member_payload)
            messages, member_collapsed = apply_rest_recovery(
                state,
                profile_id,
                end_run_on_collapse=False,
                config=DEFAULT_CONFIG,
            )
            member_name = self._member_name(state, profile_id)
            ghost_effects = '、'.join(messages) if messages else '驭鬼复苏值未变化'
            if member_collapsed:
                collapsed_members.append(member_name)
            player = state.get('players', {}).get(profile_id, {})
            owned_units = [
                unit for unit in state.get('ghost_units', [])
                if unit.get('side') == 'friendly'
                and unit.get('owner_profile_id') == profile_id
                and not unit.get('rebelled')
            ]
            all_deadlocked = bool(owned_units) and all(unit.get('deadlocked') for unit in owned_units)
            player['actions_remaining_today'] = remaining_actions(
                member_payload, len(owned_units), all_deadlocked
            )
            self.repository.save_profile_payload_in(connection, profile_id, member_payload)
            action_cap_value = int(
                player.get('actions_remaining_today', 0)
                + int(member_payload.get('daily', {}).get('used', 0))
            )
            member_rest_results.append(
                f'{member_name}：{ghost_effects}；寿命 -1 天；行动重置到 0/{action_cap_value}'
            )

        message = '全队休息了一天。' + '；'.join(member_rest_results)
        defeated = party_defeated(state)
        if collapsed_members:
            message += '。复苏失控倒下：' + '、'.join(collapsed_members)
        if defeated:
            state['phase'] = 'dead'
            if isinstance(state.get('battle'), dict):
                state['battle']['status'] = 'defeat'
            message += '。队伍已无力继续，本局结束。'
        elif collapsed_members:
            message += '；其他存活队员仍可继续。'
        return ActionResult(True, message, {'terminal': 'defeat' if defeated else ''})

    def _party_recap(
        self,
        run: Mapping[str, Any],
        state: Mapping[str, Any],
        outcome: str,
        settlements: Mapping[str, Mapping[str, Any]],
    ) -> str:
        domain = self.registry.get(
            'domains', str(run['domain_id']), str(run['pack_id']), str(run['pack_version'])
        )
        if not domain:
            return ''
        difficulty = str(state.get('difficulty', 'normal'))
        minimum_actions = int(
            (domain.data.get('difficulty_levels') or {}).get(difficulty, {}).get('minimum_party_actions', 2)
        )
        qualified = set(eligible_settlement_profiles(state, minimum_actions=minimum_actions))
        route = state.get('route', {})
        visited_ids = set(route.get('node_ids', [])[: int(route.get('node_index', 0)) + 1])
        locations = [
            str(node.get('name', node.get('id', '')))
            for node in domain.data.get('nodes', [])
            if str(node.get('id', '')) in visited_ids
        ]
        result = {
            'completed': '成功撤离',
            'retreated': '主动撤退',
            'defeat': '全队失利',
            'abandoned': '副本放弃',
        }.get(outcome, outcome)
        lines = [
            '\n团队本局回顾',
            f'结果：{result} · {difficulty}难度 · 过日 {int(state.get("days_rested", 0))} 天',
            f'路线：{" → ".join(locations) or "尚无地点记录"}',
            '队员：',
        ]
        for profile_id, player in state.get('players', {}).items():
            name = str(player.get('user_id', profile_id))
            eligible = '符合个人结算资格' if profile_id in qualified else f'行动不足 {minimum_actions} 次，未达个人结算资格'
            settlement = settlements.get(profile_id, {})
            lines.append(
                f'· {name}：行动 {int(player.get("actions_taken", 0))} 次，'
                f'HP {int(player.get("hp", 0))}/{int(player.get("max_hp", 0))}，'
                f'SAN {int(player.get("san", 0))}/{int(player.get("max_san", 0))}，{eligible}'
            )
            captures = settlement.get('captures', [])
            rewards = settlement.get('rewards', [])
            details = []
            if captures:
                capture_names = []
                for ghost_id in captures:
                    entry = self.registry.get(
                        'ghosts', str(ghost_id), str(run['pack_id']), str(run['pack_version'])
                    )
                    capture_names.append(
                        str(entry.data.get('name', ghost_id)) if entry else str(ghost_id)
                    )
                details.append(f'捕获 {"、".join(capture_names)}')
            if rewards:
                details.append(
                    '奖励 ' + '、'.join(
                        f'{("魂晶" if item.get("resource") == "soul_shards" else item.get("resource", "奖励"))} '
                        f'+{int(item.get("amount", 0))}'
                        for item in rewards
                    )
                )
            applied_relations = [
                change
                for change in settlement.get('relation_changes', [])
                if change.get('applied')
            ]
            if applied_relations:
                relation_text = []
                for change in applied_relations:
                    character_id = str(change.get('character_id', ''))
                    character = self.registry.get(
                        'characters',
                        character_id,
                        str(run['pack_id']),
                        str(run['pack_version']),
                    )
                    character_name = (
                        str(character.data.get('name', character_id))
                        if character
                        else character_id or '人物'
                    )
                    relation_text.append(
                        f"{character_name} {int(change.get('amount', 0)):+d}"
                        + (
                            f"（{int(change['value_before'])}→{int(change['value_after'])}）"
                            if isinstance(change.get('value_before'), int)
                            and isinstance(change.get('value_after'), int)
                            else ''
                        )
                    )
                details.append('关系变化 ' + '、'.join(relation_text))
            if settlement.get('unlocked_domains'):
                details.append('解锁章节 ' + '、'.join(str(item) for item in settlement['unlocked_domains']))
            if details:
                lines.append(f'  {"；".join(details)}')
        return '\n' + '\n'.join(lines)

    def _forward(self, state: dict[str, Any], run: dict[str, Any], explorer_id: str) -> tuple[bool, str]:
        if state.get('phase') != 'explore':
            return (False, '只有探索阶段可以继续前进。')
        domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
        if not domain:
            return (False, '当前副本内容版本无法读取。')
        nodes = domain.data.get('nodes', [])
        next_index = int(state['route'].get('node_index', 0)) + 1
        if next_index >= len(nodes):
            return (False, '前方已无可前进地点，请由队长发起撤离。')
        state['route']['node_index'] = next_index
        node = nodes[next_index]
        state['shared']['environment'] = dict(node.get('environment', {}))
        story_text = '\n'.join(trigger_location_events(self._stories(run), state, explorer_id, node['id']))
        difficulty = str(state.get('difficulty', 'normal'))
        encounters = [*domain.data.get('encounters', []), *extra_encounters_for_difficulty(domain.data, difficulty)]
        resolved_encounters = state.setdefault('shared', {}).setdefault('resolved_encounters', [])
        previous_battle = state.get('battle')
        if previous_battle and previous_battle.get('status') == 'victory':
            previous_encounter = str(previous_battle.get('encounter_id', ''))
            if previous_encounter and previous_encounter not in resolved_encounters:
                resolved_encounters.append(previous_encounter)
        available_encounters = []
        for encounter in encounters:
            if encounter.get('location_ref') != node.get('id'):
                continue
            if str(encounter.get('id', '')) in resolved_encounters:
                continue
            refs = encounter_refs_for_difficulty(domain.data, encounter, difficulty, 'party')
            available_encounters.append(
                {"encounter_id": str(encounter["id"]), "enemy_refs": refs}
            )
        if available_encounters:
            state["pending_encounters"] = available_encounters[1:]
            first_encounter = available_encounters[0]
            battle_text = self.engine.start_encounter(
                state, first_encounter["encounter_id"], first_encounter["enemy_refs"]
            )
            prefix = f'队伍抵达【{node.get('name', node['id'])}】，共享遭遇开始！'
            return True, '\n'.join((part for part in (story_text, prefix, battle_text) if part))
        if next_index == len(nodes) - 1:
            state['phase'] = 'extraction'
            prefix = f'队伍抵达【{node.get('name', node['id'])}】，队长可发起 `/鬼域 撤离`。'
            return True, '\n'.join((part for part in (story_text, prefix) if part))
        prefix = f'队伍前进到【{node.get('name', node['id'])}】。地点线索由全队共享。'
        return True, '\n'.join((part for part in (story_text, prefix) if part))

    def _investigate(self, state: dict[str, Any]) -> tuple[bool, str]:
        domain = self.registry.get('domains', state['domain_id'], state['pack_id'], state['pack_version'])
        if not domain:
            return (False, '当前副本内容版本无法读取。')
        index = int(state['route'].get('node_index', 0))
        nodes = domain.data.get('nodes', [])
        if index < 0 or index >= len(nodes):
            return (False, '当前地点不存在。')
        node = nodes[index]
        clues = node.get('clues', [])
        evidence = state['shared'].setdefault('exploration_evidence', {}).setdefault(node['id'], {'clue_index': 0})
        clue_index = int(evidence.get('clue_index', 0))
        if clue_index >= len(clues):
            return (False, '这个地点暂时没有新的线索。')
        clue = clues[clue_index]
        evidence['clue_index'] = clue_index + 1
        state['shared'].setdefault('clues_found', []).append({'node_id': node['id'], 'text': clue})
        counters = state['shared'].setdefault('counters', {})
        counters['clues_found'] = int(counters.get('clues_found', 0)) + 1
        return True, f'调查【{node.get('name', node['id'])}】：{clue}（线索与队伍共享）。'

    def _stories(self, run: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [entry.data for entry in self.registry.list_entries('stories', run['pack_id'], run['pack_version'])]

    @staticmethod
    def _current_location(state: Mapping[str, Any]) -> str:
        route = state.get('route', {})
        nodes = route.get('node_ids', [])
        index = int(route.get('node_index', -1))
        if 0 <= index < len(nodes):
            return str(nodes[index])
        return ''

    def investigation_response(self, identity: Identity) -> GameResponse:
        run = self.repository.get_active_run(identity)
        profile = self.repository.get_profile(identity)
        if not run or not profile or run['kind'] != 'party':
            return GameResponse('当前没有进行中的团队副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群继续：群号 {run["group_id"]}。')
        state = run['state']
        if state.get('phase') not in {'explore', 'extraction'}:
            return GameResponse('战斗期间不能调查地点。')
        explorer_id = current_explorer(state)
        location_id = self._current_location(state)
        text, choices = investigation_view(self._stories(run), state, profile['profile_id'], location_id)
        buttons = []
        if explorer_id == profile['profile_id']:
            buttons.extend(
                self._action_button(
                    identity, run,
                    {"type": "investigate_approach", "scene_id": choice["scene_id"], "approach_id": choice["id"], "approach_label": choice["label"]},
                    str(choice["label"]),
                )
                for choice in choices[:3]
            )
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            if domain:
                route_index = int(state.get('route', {}).get('node_index', 0))
                nodes = domain.data.get('nodes', [])
                if 0 <= route_index < len(nodes):
                    evidence = state.get('shared', {}).get('exploration_evidence', {}).get(location_id, {})
                    if int(evidence.get('clue_index', 0)) < len(nodes[route_index].get('clues', [])):
                        buttons.append(self._action_button(identity, run, {'type': 'investigate'}, '收集地点线索'))
        else:
            explorer = state.get('players', {}).get(str(explorer_id), {})
            text += f"\n当前由 {explorer.get('user_id', explorer_id or '无人')} 执行探索行动。"
        return GameResponse(text + '\n每项调查会消耗 1 次每日行动。', tuple(buttons[:5]))

    def dialogue_response(self, identity: Identity, character_name: str) -> GameResponse:
        run = self.repository.get_active_run(identity)
        profile = self.repository.get_profile(identity)
        if not run or not profile or run['kind'] != 'party':
            return GameResponse('当前没有可交谈的团队副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群继续：群号 {run['group_id']}。')
        if run['state'].get('phase') != 'explore':
            return GameResponse('只有探索阶段可以与剧情人物交谈。')
        current_id = current_explorer(run['state'])
        if current_id != profile['profile_id']:
            return GameResponse(f'当前轮到 {self._member_name(run['state'], current_id)} 探索。')
        character = self.registry.find_entry('characters', character_name, run['pack_id'], run['pack_version'])
        if not character:
            return GameResponse('当前地点没有这个剧情人物。')
        text, choices = dialogue_view(character.data, run['state'], profile['profile_id'], self._current_location(run['state']))
        buttons = tuple((self._action_button(identity, run, {'type': 'story_choice', 'character_id': character.data['id'], 'character_name': character.data.get('name', character.data['id']), 'choice_id': choice['id'], 'choice_label': choice['label']}, str(choice['label'])) for choice in choices[:5]))
        return GameResponse(text + ('\n选择一项对话会消耗 1 次当日行动。' if buttons else ''), buttons)

    def _settle_party(
        self,
        connection: sqlite3.Connection,
        run: dict[str, Any],
        state: dict[str, Any],
        outcome: str,
    ) -> dict[str, dict[str, Any]]:
        settlement_id = run['run_id']
        state['settlement_id'] = settlement_id
        domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
        if not domain:
            raise ValueError('pinned domain content is missing during settlement')
        difficulty = str(state.get('difficulty', 'normal'))
        minimum_actions = int((domain.data.get('difficulty_levels') or {}).get(difficulty, {}).get('minimum_party_actions', 2))
        qualified = set(eligible_settlement_profiles(state, minimum_actions=minimum_actions))
        rows = connection.execute(
            'SELECT p.* FROM run_members m '
            'JOIN profiles p ON p.profile_id = m.profile_id '
            'WHERE m.run_id = ? AND m.is_active = 1',
            (run['run_id'],),
        ).fetchall()
        settlements: dict[str, dict[str, Any]] = {}
        for row in rows:
            profile_payload = json.loads(row['payload_json'])
            settlements[str(row['profile_id'])] = settle_profile(
                profile_payload,
                state,
                row['profile_id'],
                domain.data,
                outcome,
                settlement_id,
                row['profile_id'] in qualified,
            )
            self.repository.save_profile_payload_in(connection, row['profile_id'], profile_payload)
        self.repository.save_run_state_in(connection, run['run_id'], run['version'], state, 'ended')
        connection.execute('UPDATE run_members SET is_active = 0 WHERE run_id = ?', (run['run_id'],))
        return settlements

    @staticmethod
    def _member_name(state: Mapping[str, Any], profile_id: str | None) -> str:
        if not profile_id:
            return '无人'
        player = state.get('players', {}).get(profile_id, {})
        return str(player.get('user_id', profile_id))

    def response_after_action(self, identity: Identity, message: str) -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run or run['kind'] != 'party' or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(message)
        state = run['state']
        phase = state.get('phase')
        profile = self.repository.get_profile(identity)
        player_state = state.get('players', {}).get(profile['profile_id'], {}) if profile else {}
        unit_ids = set(player_state.get('ghost_unit_ids', []))
        owned_units = [
            unit for unit in state.get('ghost_units', [])
            if unit.get('unit_id') in unit_ids and unit.get('side') == 'friendly'
            and not unit.get('rebelled')
        ]
        all_deadlocked = bool(owned_units) and all(unit.get('deadlocked') for unit in owned_units)
        action_status = daily_status_line(profile['payload'], len(owned_units), all_deadlocked) if profile else ''
        if phase == 'extraction':
            captain = self._captain_id_for_run(run, state)
            captain_member = next(
                (
                    member for member in run.get('members', [])
                    if member.get('is_active')
                    and str(member.get('profile_id', '')) == captain
                ),
                {},
            )
            captain_actions_left = self._member_remaining_actions(
                run, state, captain_member
            )
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            missing = missing_objectives(domain.data, state, captain) if domain else []
            goal_names = {
                str(goal.get('id', '')): str(goal.get('description', goal.get('id', '')))
                for goal in domain.data.get('goals', [])
            } if domain else {}
            objective_text = (
                '\n尚未完成：' + '；'.join(goal_names.get(item, item) for item in missing)
                + '\n队长可返回上一地点补查或交谈，再重新前往撤离点。'
                if missing else ''
            )
            if captain_actions_left <= 0:
                rest_button = ButtonSpec('查看休息代价', 'prompt:party:rest', input_command='/鬼域 休息')
                return GameResponse(
                    message + objective_text + '\n全队今日行动已用尽。发送 `/鬼域 休息` 查看逐名队员的过日影响并确认。',
                    (rest_button,),
                )
            target_identity = self._identity_for_profile(run, state, captain)
            button = self._action_button(target_identity, run, {'type': 'extract'}, '团队安全撤离')
            buttons = []
            if int(state.get('route', {}).get('node_index', 0)) > 0:
                buttons.append(
                    self._action_button(target_identity, run, {'type': 'backtrack'}, '返回上一地点')
                )
            buttons.append(button)
            suffix = f'\n{action_status}\n团队安全撤离消耗队长 1 次当日行动。' if action_status else ''
            return GameResponse(message + objective_text + '\n已到达撤离点，请队长确认团队撤离。' + suffix, tuple(buttons))
        if phase == 'battle':
            response = self._party_battle_response(identity, run, state, message)
            action_cost_text = (
                ''
                if '死机尝试消耗' in message
                else '\n战斗指令消耗本人 1 次当日行动。'
            )
            suffix = f'\n{action_status}' + action_cost_text if action_status else ''
            return GameResponse(response.text + suffix, response.buttons)
        if phase != 'explore':
            return GameResponse(message)
        profile_id = current_explorer(state)
        if not profile_id:
            if living_profile_ids(state):
                rest_button = ButtonSpec('查看休息代价', 'prompt:party:rest', input_command='/鬼域 休息')
                return GameResponse(
                    message + '\n全队今日行动已用尽。发送 `/鬼域 休息` 查看逐名队员的过日影响并确认。',
                    (rest_button,),
                )
            return GameResponse(message + '\n没有存活队员可以继续探索。')
        target_identity = self._identity_for_profile(run, state, profile_id)
        domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
        nodes = domain.data.get('nodes', []) if domain else []
        index = int(state.get('route', {}).get('node_index', 0))
        location = nodes[index].get('name', '未知地点') if 0 <= index < len(nodes) else '未知地点'
        player = state['players'][profile_id]
        buttons = [self._action_button(target_identity, run, {'type': 'forward'}, '前进'), self._action_button(target_identity, run, {'type': 'investigate'}, '调查')]
        if index > 0:
            buttons.append(
                self._action_button(target_identity, run, {'type': 'backtrack'}, '返回上一地点')
            )
        requester_profile = self.repository.get_profile(identity)
        requester_state = (
            state.get('players', {}).get(str(requester_profile['profile_id']), {})
            if requester_profile
            else {}
        )
        requester_alive = bool(
            requester_profile
            and requester_state.get(
                'alive', int(requester_state.get('hp', 0)) > 0
            )
            and int(requester_state.get('hp', 0)) > 0
        )
        if requester_alive:
            buttons.append(
                ButtonSpec('查看今日简报', 'prompt:daily:event', input_command='/鬼域 今日')
            )
        party_order = state.get('party', {}).get('exploration_order', [])
        member_names = '、'.join((self._member_name(state, member_id) for member_id in party_order))
        budget_text = f'\n{action_status}' if action_status else ''
        return GameResponse(f'{message}\n团队探索：{member_names}\n当前地点：{location}\n轮到 {self._member_name(state, profile_id)} 探索。（HP {player['hp']}/{player['max_hp']}，SAN {player['san']}/{player['max_san']}；线索全队共享。）{budget_text}', tuple(buttons))

    def status_response(self, identity: Identity) -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run or run['kind'] != 'party' or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse('当前群没有你的进行中团队副本。')
        state = run['state']
        players = state.get('players', {})
        names = '、'.join((f'{self._member_name(state, profile_id)} HP {player['hp']}/{player['max_hp']} SAN {player['san']}/{player['max_san']}' for profile_id, player in players.items()))
        return self.response_after_action(identity, f'团队状态\n{names}')

    def _party_battle_response(self, identity: Identity, run: dict[str, Any], state: dict[str, Any], message: str) -> GameResponse:
        battle = state.get('battle', {})
        actor_id = str(battle.get('current_actor_id', ''))
        if not actor_id:
            return GameResponse(message)
        enemies = [unit for unit in state.get('ghost_units', []) if unit.get('side') == 'enemy' if int(unit.get('hp', 0)) > 0]
        enemy_text = '、'.join((f'{unit['name']} {unit['hp']}/{unit['max_hp']} HP' for unit in enemies)) or '无'
        if actor_id.startswith('player:'):
            profile_id = actor_id.split(':', 1)[1]
            player = state['players'].get(profile_id, {})
            buttons = []
            for item_id, quantity in player.get('inventory', {}).items():
                if quantity <= 0:
                    continue
                entry = self.registry.get('items', item_id, run['pack_id'], run['pack_version'])
                if not entry:
                    continue
                if not any((effect.get('type') == 'heal' for effect in entry.data.get('effects', []))):
                    continue
                buttons.append(self._action_button(self._identity_for_profile(run, state, profile_id), run, {'type': 'item', 'item_id': item_id, 'item_name': entry.data['name'], 'target_id': 'player'}, f'使用{entry.data['name']}'))
                break
            buttons.append(self._action_button(self._identity_for_profile(run, state, profile_id), run, {'type': 'retreat'}, '尝试绝境撤离'))
            return GameResponse(f'{message}\n绝境选择队员 {self._member_name(state, profile_id)}；敌方：{enemy_text}。只能使用道具或尝试撤离。', tuple(buttons))
        actor = next((unit for unit in state.get('ghost_units', []) if unit.get('unit_id') == actor_id), None)
        if not actor:
            return GameResponse(message)
        owner_id = str(actor.get('owner_profile_id', ''))
        owner_identity = self._identity_for_profile(run, state, owner_id)
        owner = state['players'].get(owner_id, {})
        buttons = []
        if int(owner.get('actions_remaining_today', 1)) <= 0:
            member_has_battle_actor = any(
                remaining_battle_actors(
                    state,
                    profile_id,
                    int(player.get('actions_remaining_today', 0)),
                ) > 0
                for profile_id, player in state.get('players', {}).items()
            )
            if member_has_battle_actor:
                buttons.append(self._action_button(
                    owner_identity, run,
                    {'type': 'skip', 'unit_id': actor_id},
                    '自动防守',
                ))
                return GameResponse(
                    f'{message}\n{self._member_name(state, owner_id)}今日行动已尽，此驭鬼本轮自动防守，敌人仍会行动。',
                    tuple(buttons),
                )
            buttons.append(ButtonSpec('查看休息代价', 'prompt:party:rest', input_command='/鬼域 休息'))
            return GameResponse(
                f'{message}\n全队今日行动已用尽。发送 `/鬼域 休息` 查看逐名队员的过日影响并确认。',
                tuple(buttons),
            )
        if enemies:
            target = enemies[0]
            buttons.append(self._action_button(owner_identity, run, {'type': 'attack', 'unit_id': actor_id, 'target_id': target['unit_id']}, f'攻击{target['name']}'))
            ghost_data = self._ghost_entry_for_unit(run, actor)
            skills = ghost_data.data.get('skills', []) if ghost_data else []
            if skills:
                buttons.append(self._action_button(owner_identity, run, {'type': 'skill', 'unit_id': actor_id, 'skill_id': skills[0]['id'], 'skill_name': skills[0]['name'], 'target_id': target['unit_id']}, f'技能：{skills[0]['name']}'))
            buttons.append(self._action_button(owner_identity, run, {'type': 'observe', 'unit_id': actor_id, 'target_id': target['unit_id']}, '观察规律'))
            target_data = self.registry.get('ghosts', target['ghost_id'], run['pack_id'], run['pack_version'])
            controlled = len(owner.get('ghost_unit_ids', []))
            max_slots = int(owner.get('max_ghost_slots', state.get('max_ghost_slots', 2)))
            if target_data and capture_probability(target_data.data, int(target['hp']), int(target['max_hp']), 0, controlled, max_slots) is not None:
                buttons.append(self._action_button(owner_identity, run, {'type': 'capture', 'unit_id': actor_id, 'target_id': target['unit_id']}, '尝试捕获'))
        buttons.append(self._action_button(owner_identity, run, {'type': 'skip', 'unit_id': actor_id}, '防守并跳过'))
        return GameResponse(f'{message}\n轮到 {self._member_name(state, owner_id)} 指挥【{actor['name']}】（忠诚度 {actor.get('loyalty', 0):.0f}）。本人 HP {owner.get('hp', 0)}/{owner.get('max_hp', 0)}、SAN {owner.get('san', 0)}/{owner.get('max_san', 0)}；共享敌方：{enemy_text}。', tuple(buttons[:5]))

    def _action_button(self, identity: Identity, run: dict[str, Any], action: dict[str, Any], label: str) -> ButtonSpec:
        action_id = self.repository.issue_action(identity, 'party_action', {'run_id': run['run_id'], 'expected_version': run['version'], 'action': action})
        command = self._command_for_action(run, action)
        return ButtonSpec(label, action_id, input_command=command)

    def _ghost_entry_for_unit(self, run: Mapping[str, Any], unit: Mapping[str, Any]):
        return self.registry.get(
            'ghosts',
            str(unit.get('ghost_id', '')),
            str(unit.get('ghost_pack_id') or run['pack_id']),
            str(unit.get('ghost_pack_version') or run['pack_version']),
        )

    def _command_for_action(self, run: dict[str, Any], action: dict[str, Any]) -> str:
        state = run.get('state', {})
        kind = action.get('type')
        def unit_name(target_id: Any) -> str:
            if not isinstance(state, dict):
                return ''
            unit = next((item for item in state.get('ghost_units', []) if item.get('unit_id') == target_id), None)
            return str(unit.get('name', '')) if unit else ''

        simple = {'forward': '前进', 'backtrack': '返回', 'investigate': '调查 线索', 'extract': '撤离', 'retreat': '撤退', 'guard': '护主', 'skip': '跳过', 'rest': '休息 确认'}
        if kind in simple:
            return f'/鬼域 {simple[kind]}'
        if kind == 'story_choice':
            return f'/鬼域 选择 {action.get('character_name', action.get('character_id', ''))} {action.get('choice_label', action.get('choice_id', ''))}'.strip()
        if kind == 'investigate_approach':
            return f'/鬼域 调查 方式 {action.get('approach_label', action.get('approach_id', ''))}'.strip()
        if kind == 'daily_event_choice':
            return f'/鬼域 事件 {action.get('choice_label', action.get('choice_id', ''))}'.strip()
        if kind == 'daily_event_skip':
            return '/鬼域 今日 跳过'
        if kind == 'deadlock':
            ghost_id = str(action.get('target', ''))
            ghost = next(
                (unit for unit in state.get('ghost_units', []) if unit.get('ghost_id') == ghost_id),
                None,
            )
            target = str(ghost.get('name', ghost_id)) if ghost else ghost_id
            return f'/鬼域 死机 {target}'.strip()
        if kind == 'item':
            target_id = str(action.get('target_id', ''))
            target = '玩家' if target_id == 'player' else unit_name(target_id)
            return f'/鬼域 使用 {action.get('item_name', action.get('item_id', ''))} {target}'.strip()
        if not isinstance(state, dict) or not state:
            return ''
        battle = state.get('battle', {}) if isinstance(state, dict) else {}
        unit_id = str(
            action.get('unit_id')
            or (battle.get('current_actor_id') if isinstance(battle, dict) else '')
            or ''
        )
        players = state.get('players', {})
        owner_id = next((pid for pid, player in players.items() if unit_id in player.get('ghost_unit_ids', [])), str(run.get('leader_profile_id', '')))
        ids = list(players.get(owner_id, {}).get('ghost_unit_ids', []))
        slot = int(action.get('slot', 0) or 0) or (
            ids.index(unit_id) + 1 if unit_id in ids else 1
        )

        if kind == 'attack':
            return f'/鬼域 指挥 {slot} 攻击 {unit_name(action.get('target_id'))}'.strip()
        if kind == 'skill':
            return f'/鬼域 指挥 {slot} 技能 {action.get('skill_name', action.get('skill_id', ''))} {unit_name(action.get('target_id'))}'.strip()
        if kind == 'observe':
            return f'/鬼域 观察 {unit_name(action.get('target_id'))}'.strip()
        if kind == 'capture':
            item_id = str(action.get('item_id', ''))
            item = f' {item_id}' if item_id else ''
            return f'/鬼域 捕获 {unit_name(action.get('target_id'))}{item}'.strip()
        if kind == 'escort_retreat':
            return f'/鬼域 指挥 {slot} 护送后撤'
        return ''

    @staticmethod
    def _identity_for_profile(run: Mapping[str, Any], state: Mapping[str, Any], profile_id: str) -> Identity:
        player = state.get('players', {}).get(profile_id, {})
        return Identity(str(run['adapter_id']), str(run['adapter_id']), str(player.get('user_id', profile_id)), str(run['group_id']))


