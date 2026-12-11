from __future__ import annotations
import hashlib
import sqlite3
import time
import uuid
from collections.abc import Mapping
from typing import Any
from ..engine.battle import BattleEngine
from ..engine.daily import consume as consume_action
from ..engine.daily import pass_day, remaining as remaining_actions, status_line as daily_status_line
from ..engine.recovery import (DEFAULT_CONFIG, action_cap, apply_rest_recovery, attempt_deadlock)
from ..engine.campaign import (difficulty_is_unlocked, encounter_refs_for_difficulty, extra_encounters_for_difficulty, settle_profile)
from ..engine.ghost_control import (build_solo_run_state, capture_probability, recruit_once, recruit_replacement_once, resolve_owned_ghost_entry, stored_deadlocked_ghost_ids, stored_ghost_recovery)
from ..engine.models import (ActionResult, ButtonSpec, GameResponse, Identity)
from ..engine.events import (
    apply_event_choice,
    ensure_daily_event,
    skip_daily_event,
    update_campaign_event_receipt,
)
from ..engine.story import (apply_dialogue_choice, apply_investigation_choice, dialogue_view, investigation_approach, investigation_view, missing_objectives, trigger_location_events)
from ..storage.repository import GameRepository

class SoloRunService:
    def __init__(self, repository: GameRepository, registry: Any, max_ghost_slots: int=2):
        self.repository = repository
        self.registry = registry
        self.engine = BattleEngine(registry, DEFAULT_CONFIG)
        self.max_ghost_slots = max(1, int(max_ghost_slots))

    def recruit(
        self,
        identity: Identity,
        recruitment_seed: str | None = None,
        recovery_recruitment: bool = False,
    ) -> ActionResult:
        domain = self.registry.find_domain('七中学校')
        if not domain:
            return ActionResult(False, '七中学校内容尚未加载，暂时无法完成总部招募。')
        manifest = self.registry.get_manifest(domain.pack_id, domain.version)
        if not manifest:
            return ActionResult(False, '总部起始驭鬼配置缺失，请管理员检查内容包。')
        with self.repository.transaction() as connection:
            if recovery_recruitment and self.repository.active_run_in(connection, identity):
                return ActionResult(False, '副本进行中不能进行恢复招募；结束当前副本后再试。')
            profile, created = self.repository.ensure_profile_in(connection, identity)
            payload = dict(profile['payload'])
            if recovery_recruitment:
                self.repository.restore_ghost_recovery_from_history_in(
                    connection, str(profile['profile_id']), payload
                )
                owned_ids = [str(item) for item in payload.get('owned_ghost_ids', [])]
                active_ids = payload.get('active_ghost_ids')
                if not isinstance(active_ids, list) or not active_ids:
                    starter_id = str(payload.get('starter_ghost_id', owned_ids[0] if owned_ids else ''))
                    active_ids = [starter_id] if starter_id else []
                active_ids = [str(item) for item in active_ids]
                deadlocked_ids = stored_deadlocked_ghost_ids(payload)
                collapsed_owned_ids = [
                    ghost_id
                    for ghost_id in owned_ids
                    if ghost_id not in deadlocked_ids
                    and stored_ghost_recovery(payload, ghost_id)
                    >= DEFAULT_CONFIG.collapse_threshold
                ]
                collapsed_ids = [
                    ghost_id for ghost_id in active_ids if ghost_id in collapsed_owned_ids
                ]
                viable_owned_ids = [
                    ghost_id
                    for ghost_id in owned_ids
                    if ghost_id not in deadlocked_ids
                    and stored_ghost_recovery(payload, ghost_id)
                    < DEFAULT_CONFIG.collapse_threshold
                ]
                if not collapsed_ids and collapsed_owned_ids and len(viable_owned_ids) <= 1:
                    collapsed_ids = collapsed_owned_ids
                if not collapsed_ids:
                    return ActionResult(False, '当前编队尚无达到复苏失控阈值的驭鬼；失控驭鬼无法继续出战。')
                replacement_manifest = dict(manifest)
                replacement_manifest['starter_ghost_pool'] = [
                    {
                        **dict(candidate),
                        'pack_id': domain.pack_id,
                        'pack_version': domain.version,
                    }
                    for candidate in manifest.get('starter_ghost_pool', [])
                    if isinstance(candidate, Mapping)
                ]
                fallback_by_id: dict[str, Any] = {}
                for entry in self.registry.entries.values():
                    if entry.content_type != 'ghosts':
                        continue
                    ghost_id = str(entry.data.get('id', ''))
                    if not ghost_id:
                        continue
                    current_entry = self.registry.get(
                        'ghosts', ghost_id, domain.pack_id, domain.version
                    )
                    previous = fallback_by_id.get(ghost_id)
                    if current_entry is not None:
                        fallback_by_id[ghost_id] = current_entry
                    elif previous is None or self.registry._version_key(entry.version) > self.registry._version_key(previous.version):
                        fallback_by_id[ghost_id] = entry
                try:
                    replacement = recruit_replacement_once(
                        owned_ids,
                        replacement_manifest,
                        recruitment_seed,
                        fallback_ghosts=[
                            {
                                'ghost_ref': ghost_id,
                                'pack_id': entry.pack_id,
                                'pack_version': entry.version,
                            }
                            for ghost_id, entry in sorted(fallback_by_id.items())
                        ],
                    )
                except (KeyError, TypeError, ValueError) as error:
                    return ActionResult(False, f'总部恢复招募配置无效：{error}')
                if not replacement:
                    return ActionResult(False, '总部起始驭鬼池中没有可补充的新驭鬼。')
                replacement_id = str(replacement.get('ghost_ref', ''))
                replacement_pack_id = str(replacement.get('pack_id', ''))
                replacement_version = str(replacement.get('pack_version', ''))
                replacement_entry = self.registry.get(
                    'ghosts', replacement_id, replacement_pack_id, replacement_version
                )
                if not replacement_id or replacement_entry is None:
                    return ActionResult(False, '恢复招募的驭鬼没有可用的内容包版本引用。')
                payload['owned_ghost_ids'] = [*owned_ids, replacement_id]
                payload['active_ghost_ids'] = [
                    ghost_id for ghost_id in active_ids if ghost_id not in collapsed_ids
                ] + [replacement_id]
                refs = payload.get('owned_ghost_refs')
                if not isinstance(refs, dict):
                    refs = {}
                refs[replacement_id] = {
                    'pack_id': replacement_entry.pack_id,
                    'pack_version': replacement_entry.version,
                }
                payload['owned_ghost_refs'] = refs
                self.repository.save_profile_payload_in(connection, profile['profile_id'], payload)
                replacement_name = str(replacement_entry.data.get('name', replacement_id))
                return ActionResult(True, f'恢复招募成功：总部补发【{replacement_name}】并切换为当前出战驭鬼；原驭鬼仍保留在档案中。')
            try:
                ghost_id = recruit_once(payload, manifest, recruitment_seed)
            except (KeyError, TypeError, ValueError) as error:
                return ActionResult(False, f'总部起始驭鬼配置无效：{error}')
            if not ghost_id or not self.registry.get('ghosts', ghost_id, domain.pack_id, domain.version):
                return ActionResult(False, '起始驭鬼未注册到当前内容版本。')
            refs = payload.get('owned_ghost_refs')
            if not isinstance(refs, dict):
                refs = {}
            refs.setdefault(ghost_id, {'pack_id': domain.pack_id, 'pack_version': domain.version})
            payload['owned_ghost_refs'] = refs
            payload.setdefault('active_ghost_ids', [ghost_id])
            payload.setdefault('max_ghost_slots', self.max_ghost_slots)
            payload.setdefault('lifespan_days', 90)
            payload.setdefault('lifespan_started_at', time.time())
            self.repository.save_profile_payload_in(connection, profile['profile_id'], payload)
        if created:
            return ActionResult(True, f'总部档案已建立，随机配发初始驭鬼【{self._ghost_name(domain.pack_id, domain.version, ghost_id)}】。\n七中学校委托补给将在开局时发放。')
        return ActionResult(True, f'总部档案已保存；你的初始驭鬼是【{self._ghost_name(domain.pack_id, domain.version, ghost_id)}】，不会因重复招募而重抽。')

    def mode_button(self, identity: Identity, domain: dict[str, Any], pack_id: str, version: str, difficulty: str='normal') -> ButtonSpec:
        action_id = f'prompt:solo:{'hard' if difficulty == 'hard' else 'normal'}'
        label = ('困难' if difficulty == 'hard' else '普通') + '·单人'
        command = f'/鬼域 开局 {domain.get('name', '七中学校')} 单人 {'困难' if difficulty == 'hard' else '普通'}'
        return ButtonSpec(label, action_id, input_command=command)

    def create(self, identity: Identity, action_id: str) -> ActionResult:
        def create_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            active = self.repository.active_run_in(connection, identity)
            if active:
                return ActionResult(False, '你已有进行中的副本；请回原群继续或先结束当前副本。', {'run': active})
            profile, _created = self.repository.ensure_profile_in(connection, identity)
            profile_payload = dict(profile['payload'])
            self.repository.restore_ghost_recovery_from_history_in(
                connection, str(profile['profile_id']), profile_payload
            )
            if not profile_payload.get('owned_ghost_ids'):
                return ActionResult(False, '请先发送 `/鬼域 开始` 接受总部招募并获得初始驭鬼。')
            pack_id, version = str(payload['pack_id']), str(payload['pack_version'])
            domain_entry = self.registry.get('domains', str(payload['domain_id']), pack_id, version)
            if not domain_entry:
                return ActionResult(False, '副本内容版本不存在。')
            starter_id = str(profile_payload.get('starter_ghost_id', profile_payload['owned_ghost_ids'][0]))
            if starter_id not in profile_payload['owned_ghost_ids']:
                return ActionResult(False, '档案中的初始驭鬼不在永久驭鬼列表中，请检查存档。')
            difficulty = str(payload.get('difficulty', 'normal'))
            if not difficulty_is_unlocked(profile_payload, domain_entry.data, difficulty):
                return ActionResult(False, f'委托难度 `{difficulty}` 尚未解锁。')
            refs = profile_payload.get('owned_ghost_refs')
            if not isinstance(refs, dict):
                refs = {}
            for owned_id in profile_payload['owned_ghost_ids']:
                ghost_id = str(owned_id)
                entry = resolve_owned_ghost_entry(self.registry, profile_payload, ghost_id, pack_id, version)
                if entry is None:
                    return ActionResult(False, f'档案中的驭鬼【{ghost_id}】缺少可用内容版本，无法开启副本。')
                refs.setdefault(ghost_id, {'pack_id': entry.pack_id, 'pack_version': entry.version})
            profile_payload['owned_ghost_refs'] = refs
            starter_ref = refs[starter_id]
            profile_payload.setdefault('starter_pack_id', starter_ref['pack_id'])
            profile_payload.setdefault('starter_pack_version', starter_ref['pack_version'])
            profile_payload.setdefault('active_ghost_ids', [starter_id])
            profile_payload.setdefault('max_ghost_slots', self.max_ghost_slots)
            run_profile = {**profile, 'payload': profile_payload, 'pack_id': pack_id, 'pack_version': version}
            try:
                state = build_solo_run_state(run_profile, domain_entry.data, self.registry, difficulty)
            except (KeyError, TypeError, ValueError) as error:
                return ActionResult(False, f'无法建立副本：{error}')
            first_node = domain_entry.data['nodes'][0]
            story_text = '\n'.join(
                trigger_location_events(
                    self._stories({'pack_id': pack_id, 'pack_version': version}),
                    state,
                    str(profile['profile_id']),
                    str(first_node['id']),
                )
            )
            self.repository.save_profile_payload_in(connection, profile['profile_id'], profile_payload)
            run = self.repository.create_run_in(connection, identity, profile['profile_id'], 'solo', payload['domain_id'], pack_id, version, 'active', state)
            domain_name = str(domain_entry.data.get('name', payload['domain_id']))
            message = f'{domain_name}单人副本已建立（编号 {run['invite_code']}）。'
            if story_text:
                message = f'{message}\n{story_text}'
            return ActionResult(True, message, {'run_id': run['run_id']})

        return self.repository.perform_action(identity, action_id, 'select_solo', create_in)

    def perform_text_action(self, identity: Identity, action: dict[str, Any]) -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run:
            return GameResponse('你当前没有进行中的单人副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群继续：群号 {run['group_id']}。')
        if run['kind'] != 'solo':
            return GameResponse('团队战斗指令将在团队战斗阶段接入。')
        key = identity.message_id
        action_id = hashlib.sha256(f'{identity.adapter_id}:{identity.user_id}:{identity.group_id}:{key}'.encode()).hexdigest() if key else uuid.uuid4().hex
        if action.get('type') == 'confirm_abandon_solo':
            pending_id = self.repository.issue_action(
                identity,
                'confirm_abandon_solo',
                {'run_id': run['run_id'], 'expected_version': run['version']},
                action_id=action_id,
            )
            result = self.confirm_abandon(identity, pending_id)
            return GameResponse(result.message)
        pending_id = self.repository.issue_action(identity, 'solo_action', {'run_id': run['run_id'], 'expected_version': run['version'], 'action': action}, action_id=action_id)
        return self.perform_action(identity, pending_id)

    def rest_confirmation(self, identity: Identity) -> GameResponse:
        """Show the solo rest cost before accepting the day-advance command.

        Args:
            identity: Owner of the active solo run.

        Returns:
            A rest-impact preview and confirmation prompt, or the reason rest
            is unavailable.
        """
        run = self.repository.get_active_run(identity)
        profile = self.repository.get_profile(identity)
        if not run or run['kind'] != 'solo' or not profile:
            return GameResponse('当前没有可休息的单人副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群休息：群号 {run["group_id"]}。')
        state = run['state']
        profile_id = str(profile['profile_id'])
        player = state.get('players', {}).get(profile_id, {})
        if not player.get('alive', int(player.get('hp', 0)) > 0) or int(
            player.get('hp', 0)
        ) <= 0:
            return GameResponse('你已死亡，无法休息。')
        owned_units = [
            unit for unit in state.get('ghost_units', [])
            if unit.get('side') == 'friendly'
            and unit.get('owner_profile_id') == profile_id
            and not unit.get('rebelled')
        ]
        all_deadlocked = bool(owned_units) and all(
            unit.get('deadlocked') for unit in owned_units
        )
        payload = profile['payload']
        remaining = remaining_actions(payload, len(owned_units), all_deadlocked)
        cap = action_cap(len(owned_units), all_deadlocked)
        if remaining > 0:
            return GameResponse(
                f'今日还剩 {remaining} 次行动（上限 {cap}）；行动用尽后才能休息过日。'
            )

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
        message = (
            '休息将推进游戏日一天。'
            + '；'.join(ghost_impacts)
            + f'。寿命 -1 天；行动重置到 0/{projected_action_cap}。\n'
            '若确认，请发送 `/鬼域 休息 确认`。'
        )
        button = ButtonSpec(
            '确认休息过日',
            'prompt:solo:rest-confirm',
            input_command='/鬼域 休息 确认',
        )
        return GameResponse(message, (button,))

    def button_action(self, identity: Identity, action_id: str) -> GameResponse:
        return self.perform_action(identity, action_id)

    def perform_action(self, identity: Identity, action_id: str) -> GameResponse:
        result = self.repository.perform_action(identity, action_id, 'solo_action', (lambda conn, payload: self._apply_action(conn, identity, payload)))
        suffix = '（此操作已处理，未重复结算。）' if result.replayed else ''
        return self.response_after_action(identity, result.message + suffix)

    def _apply_action(self, connection: sqlite3.Connection, identity: Identity, payload: dict[str, Any]) -> ActionResult:
        run = self.repository.run_snapshot_in(connection, str(payload.get('run_id', '')))
        profile = self.repository.profile_in(connection, identity)
        if not run or not profile:
            return ActionResult(False, '副本或个人档案不存在。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return ActionResult(False, '只能在副本发起群操作。')
        if run['version'] != payload.get('expected_version'):
            return ActionResult(False, '副本状态已变化，请重新查看后再操作。')
        if run['kind'] != 'solo' or run['leader_profile_id'] != profile['profile_id']:
            return ActionResult(False, '只有本局单人副本所有者可以操作。')
        if run['status'] != 'active':
            return ActionResult(False, '副本已经结束。')
        state = run['state']
        campaign_payload = dict(profile['payload'])
        owned_units = [unit for unit in state.get('ghost_units', []) if unit.get('side') == 'friendly' if unit.get('owner_profile_id') == profile['profile_id'] if not unit.get('rebelled')]
        all_deadlocked = bool(owned_units) and all((unit.get('deadlocked') for unit in owned_units))
        action = self._resolve_action(state, profile['profile_id'], dict(payload.get('action', {})))
        kind = action.get('type')
        deadlock_action_cost = max(1, int(DEFAULT_CONFIG.deadlock_action_cost))
        if kind == 'backtrack':
            route = state.get('route', {})
            if state.get('phase') not in {'explore', 'extraction'}:
                return ActionResult(False, '战斗期间不能返回地点。')
            if int(route.get('node_index', 0)) <= 0:
                return ActionResult(False, '已经在副本入口，无法继续返回。')
        if kind == 'deadlock' and state.get('phase') == 'battle':
            actor_id = str(state.get('battle', {}).get('current_actor_id', ''))
            actor = self._unit(state, actor_id)
            if (
                not actor
                or actor.get('side') != 'friendly'
                or actor.get('owner_profile_id') != profile['profile_id']
            ):
                return ActionResult(
                    False,
                    '只有轮到你当前行动的驭鬼时才能尝试死机；'
                    f'本次未消耗 {deadlock_action_cost} 次行动或 '
                    f'{DEFAULT_CONFIG.deadlock_san_cost} SAN。',
                )
        if kind == 'deadlock' and state.get('phase') not in {'explore', 'battle'}:
            return ActionResult(
                False,
                '当前阶段不能尝试死机；'
                f'本次未消耗 {deadlock_action_cost} 次行动或 '
                f'{DEFAULT_CONFIG.deadlock_san_cost} SAN。',
            )
        if kind == 'rest':
            player = state.get('players', {}).get(profile['profile_id'], {})
            if not player.get('alive', int(player.get('hp', 0)) > 0) or int(player.get('hp', 0)) <= 0:
                return ActionResult(False, '你已死亡，无法休息。')
            left = remaining_actions(campaign_payload, len(owned_units), all_deadlocked)
            if left > 0:
                return ActionResult(False, f'今日还剩 {left} 次行动，行动用尽后才能休息过日。')
            game_date = pass_day(campaign_payload)
            state['days_rested'] = int(state.get('days_rested', 0)) + 1
            recovery_messages, collapsed = apply_rest_recovery(state, profile['profile_id'])
            recovery_text = '；'.join(recovery_messages) if recovery_messages else '没有可增加复苏值的未死机驭鬼'
            message = f'你休息了一天，游戏日期推进到 {game_date}。{recovery_text}。剩余寿命减少 1 天，今日行动已重置。'
            if collapsed:
                message += '厉鬼复苏失控，本局结束。'
            ok, terminal = True, None
        else:
            action_cost = 1
            if kind == 'deadlock':
                action_cost = deadlock_action_cost
            event_choice = None
            event_entry = None
            if kind in {'daily_event_choice', 'daily_event_skip'}:
                if state.get('phase') not in {'explore', 'extraction'}:
                    return ActionResult(False, '战斗期间不能处理总部简报。')
                event_entry = ensure_daily_event(campaign_payload, self.registry, profile['profile_id'])
                if not event_entry:
                    return ActionResult(False, '当前没有可用的总部简报。')
                if kind == 'daily_event_choice':
                    event_choice = next((choice for choice in event_entry.data.get('choices', []) if choice.get('id') == action.get('choice_id')), None)
                    if not event_choice or campaign_payload.get('daily_event_state', {}).get('resolved'):
                        return ActionResult(False, '今日的总部简报选项不存在或已经处理。')
                    action_cost = int(event_choice.get('cost', 1))
                elif campaign_payload.get('daily_event_state', {}).get('resolved'):
                    return ActionResult(False, '今日的总部简报已经处理。')
                else:
                    action_cost = 0
            if kind == 'investigate_approach':
                location_id = self._current_location(state)
                approach = investigation_approach(
                    self._stories(run), state, profile['profile_id'],
                    str(action.get('scene_id', '')), str(action.get('approach_id', '')), location_id,
                )
                if approach is None:
                    return ActionResult(False, '调查方式不存在、条件不满足或已经完成。请重新查看当前地点。')
                action_cost = int(approach.get('cost', 1))
            if kind == 'daily_event_skip':
                allowed, daily_message = True, ''
            else:
                allowed, daily_message = consume_action(campaign_payload, len(owned_units), all_deadlocked, action_cost)
            if not allowed:
                if kind == 'deadlock':
                    left = remaining_actions(
                        campaign_payload, len(owned_units), all_deadlocked
                    )
                    return ActionResult(
                        False,
                        f'死机需要 {action_cost} 次行动；今日还剩 {left} 次，未消耗行动或 SAN。',
                    )
                return ActionResult(False, daily_message)
            if kind == 'daily_event_choice':
                ok, message, _cost = apply_event_choice(
                    campaign_payload, event_entry, str(action.get('choice_id', '')),
                )
                terminal = None
                if ok:
                    self._count_solo_action(state, profile['profile_id'])
                    state['players'][profile['profile_id']]['npc_relations'] = dict(campaign_payload.get('npc_relations', {}))
                    state['players'][profile['profile_id']]['campaign_memories'] = list(campaign_payload.get('campaign_memories', []))
                    message += f'\n今日行动已使用 {action_cost} 次。'
                    update_campaign_event_receipt(
                        campaign_payload,
                        event_entry,
                        str(action.get('choice_id', '')),
                        message
                        + '\n'
                        + daily_status_line(
                            campaign_payload, len(owned_units), all_deadlocked
                        ),
                    )
            elif kind == 'daily_event_skip':
                ok, message = skip_daily_event(campaign_payload, event_entry)
                terminal = None
                if ok:
                    state['players'][profile['profile_id']]['campaign_memories'] = list(campaign_payload.get('campaign_memories', []))
                    update_campaign_event_receipt(
                        campaign_payload,
                        event_entry,
                        'skip',
                        message
                        + '\n'
                        + daily_status_line(
                            campaign_payload, len(owned_units), all_deadlocked
                        ),
                        outcome='skipped',
                    )
            elif kind == 'investigate_approach' and state.get('phase') in {'explore', 'extraction'}:
                ok, message = apply_investigation_choice(
                    self._stories(run), state, profile['profile_id'],
                    str(action.get('scene_id', '')), str(action.get('approach_id', '')),
                    self._current_location(state),
                )
                terminal = None
                if ok:
                    self._count_solo_action(state, profile['profile_id'])
            elif kind == 'deadlock':
                ok, message = self._deadlock(state, profile['profile_id'], str(action.get('target', '')))
                terminal = None
                if ok:
                    self._count_solo_action(
                        state, profile['profile_id'], action_cost
                    )
                    message += (
                        f'\n死机尝试消耗 {action_cost} 次当日行动与 '
                        f'{DEFAULT_CONFIG.deadlock_san_cost} SAN。'
                    )
                    if state.get('phase') == 'battle':
                        state['battle']['cursor'] += 1
                        continuation = self.engine._advance(state)
                        if continuation:
                            message += '\n' + continuation
                        terminal = self._outcome(state, None)
            elif kind == 'forward':
                ok, message = self._forward(state, run)
                terminal = None
                if ok:
                    self._count_solo_action(state, profile['profile_id'])
            elif kind == 'backtrack':
                domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
                if not domain:
                    return ActionResult(False, '当前副本内容版本无法读取。')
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
                        f'你返回到【{node.get("name", node["id"])}】，可以重新调查或交谈。',
                        story_text,
                    ) if part
                )
                terminal = None
                self._count_solo_action(state, profile['profile_id'])
            elif kind == 'extract':
                ok, message, terminal = self._extract(state, profile['profile_id'])
                if ok:
                    self._count_solo_action(state, profile['profile_id'])
            elif kind == 'investigate' and state.get('phase') in {'explore', 'extraction'}:
                ok, message = self._investigate(state)
                terminal = None
                if ok:
                    self._count_solo_action(state, profile['profile_id'])
            elif kind == 'story_choice' and state.get('phase') == 'explore':
                character = self.registry.get('characters', str(action.get('character_id', '')), run['pack_id'], run['pack_version'])
                if not character:
                    return ActionResult(False, '剧情人物不存在于本局固定内容版本。')
                location = self._current_location(state)
                if character.data.get('location_ref') != location:
                    return ActionResult(False, '该人物当前不在此地点。')
                ok, message = apply_dialogue_choice(character.data, state, profile['profile_id'], str(action.get('choice_id', '')))
                terminal = None
                if ok:
                    self._count_solo_action(state, profile['profile_id'])
            elif kind == 'retreat' and state.get('phase') != 'battle':
                state['phase'] = 'retreated'
                ok, message, terminal = True, '你选择从当前地点撤离；成功撤离会保留本局捕获。', 'ended'
                self._count_solo_action(state, profile['profile_id'])
            else:
                ok, message, terminal = self.engine.act(state, profile['profile_id'], action)
        if not ok:
            if kind == 'deadlock':
                message += (
                    f'\n死机失败条件未满足，本次未消耗 '
                    f'{action_cost} 次行动或 {DEFAULT_CONFIG.deadlock_san_cost} SAN。'
                )
            return ActionResult(False, message)
        profile_payload = campaign_payload
        outcome = self._outcome(state, terminal)
        if outcome:
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            if domain:
                settlement = settle_profile(profile_payload, state, profile['profile_id'], domain.data, outcome, run['run_id'], True)
                message += self._progress_text(settlement, state, profile['profile_id'], domain.data)
        else:
            player_state = state.get('players', {}).get(profile['profile_id'], {})
            journal = profile_payload.setdefault('discovered_rules', [])
            for rule_id in player_state.get('discovered_rules', []):
                if rule_id not in journal:
                    journal.append(rule_id)
        self.repository.save_profile_payload_in(connection, profile['profile_id'], profile_payload)
        ended = outcome is not None
        self.repository.save_run_state_in(connection, run['run_id'], run['version'], state, 'ended' if ended else None)
        if ended:
            connection.execute('UPDATE run_members SET is_active = 0 WHERE run_id = ?', (run['run_id'],))
        return ActionResult(True, message, {'terminal': outcome or ''})

    @staticmethod
    def _count_solo_action(
        state: dict[str, Any], profile_id: str, action_count: int = 1
    ) -> None:
        player = state.get('players', {}).get(profile_id)
        if player is not None:
            player['actions_taken'] = int(player.get('actions_taken', 0)) + max(
                1, int(action_count)
            )

    @staticmethod
    def _outcome(state: dict[str, Any], terminal: str | None) -> str | None:
        if state.get('phase') == 'extracted':
            return 'completed'
        if state.get('phase') == 'retreated':
            return 'retreated'
        if state.get('phase') == 'dead':
            return 'dead'
        return 'abandoned' if terminal == 'abandoned' else None

    def _resolve_action(self, state: dict[str, Any], profile_id: str, action: dict[str, Any]) -> dict[str, Any]:
        player = state.get('players', {}).get(profile_id, {})
        slot = action.pop('slot', None)
        if slot is not None:
            try:
                index = int(slot) - 1
                action['unit_id'] = player['ghost_unit_ids'][index]
            except (ValueError, IndexError, KeyError, TypeError):
                action['unit_id'] = 'invalid-slot'
        actor = self._unit(state, str(action.get('unit_id', ''))) if action.get('unit_id') else None
        action_type = action.get('type')
        if action_type in {'skill', 'attack', 'capture', 'observe'}:
            if not action.get('target_id'):
                target_label = str(action.pop('target', ''))
                enemies = [u for u in state.get('ghost_units', []) if u.get('side') == 'enemy' if int(u.get('hp', 0)) > 0]
                if target_label:
                    entry = self.registry.find_entry('ghosts', target_label, state['pack_id'], state['pack_version'])
                    ghost_id = entry.data['id'] if entry else target_label.casefold()
                    found = next((u for u in enemies if u['ghost_id'].casefold() == str(ghost_id).casefold() or u['name'].casefold() == target_label.casefold()), None)
                else:
                    found = enemies[0] if enemies else None
                action['target_id'] = found['unit_id'] if found else ''
        if action_type in {'item', 'capture'}:
            item_label = str(action.get('item_id', ''))
            entry = self.registry.find_entry('items', item_label, state['pack_id'], state['pack_version'])
            if entry:
                action['item_id'] = entry.data['id']
            target_label = str(action.get('target', '')) if action_type == 'item' else ''
            if target_label.casefold() in {'player', '玩家'}:
                action['target_id'] = 'player'
            elif target_label:
                ghost = self.registry.find_entry('ghosts', target_label, state['pack_id'], state['pack_version'])
                wanted_id = ghost.data['id'] if ghost else target_label.casefold()
                found = next((u for u in state.get('ghost_units', []) if int(u.get('hp', 0)) > 0 and (u.get('ghost_id', '').casefold() == str(wanted_id).casefold() or u.get('name', '').casefold() == target_label.casefold())), None)
                action['target_id'] = found['unit_id'] if found else 'invalid-target'
            elif not action.get('target_id'):
                action['target_id'] = 'player'
        if action_type == 'skill' and actor:
            skill_label = str(action.get('skill_id', ''))
            data = self._ghost_entry_for_unit(state, actor)
            if data:
                skill = next((s for s in data.data.get('skills', []) if s.get('id', '').casefold() == skill_label.casefold() or s.get('name', '').casefold() == skill_label.casefold()), None)
                if not skill and not skill_label:
                    if data.data.get('skills'):
                        skill = data.data['skills'][0]
                if skill:
                    action['skill_id'] = skill['id']
        return action

    def _deadlock(self, state: dict[str, Any], profile_id: str, target: str) -> tuple[bool, str]:
        return attempt_deadlock(
            state, profile_id, target, self.registry, DEFAULT_CONFIG
        )

    def _forward(self, state: dict[str, Any], run: dict[str, Any]) -> tuple[bool, str]:
        if state.get('phase') != 'explore':
            return (False, '只有探索阶段可以继续前进。')
        domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
        if not domain:
            return (False, '当前副本内容版本无法读取。')
        nodes = domain.data.get('nodes', [])
        route = state['route']
        next_index = int(route['node_index']) + 1
        if next_index >= len(nodes):
            return (False, '前方已无可前进地点，请选择撤离或结束副本。')
        route_note = ''
        story_flags = state.get('shared', {}).get('story_flags', {})
        if (
            domain.data.get('id') == 'hungry_ghost_city'
            and next_index < len(nodes)
            and nodes[next_index].get('id') == 'city_square'
            and story_flags.get('safe_route')
        ):
            evacuation_index = next(
                (
                    index
                    for index, candidate in enumerate(nodes)
                    if '撤离' in candidate.get('tags', [])
                ),
                None,
            )
            if evacuation_index is not None and evacuation_index > next_index:
                skipped_node_ids = route.setdefault('skipped_node_ids', [])
                square_id = str(nodes[next_index].get('id', ''))
                if square_id and square_id not in skipped_node_ids:
                    skipped_node_ids.append(square_id)
                next_index = evacuation_index
                route_note = '按刘小雨给出的安全路线绕过了中心广场。'
        route['node_index'] = next_index
        node = nodes[next_index]
        state['shared']['environment'] = dict(node.get('environment', {}))
        profile_id = run['leader_profile_id']
        story_text = '\n'.join(trigger_location_events(self._stories(run), state, profile_id, node['id']))
        name = node.get('name', node['id'])
        encounters = [*domain.data.get('encounters', []), *extra_encounters_for_difficulty(domain.data, state.get('difficulty', 'normal'))]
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
            refs = encounter_refs_for_difficulty(domain.data, encounter, state.get('difficulty', 'normal'), 'solo')
            available_encounters.append(
                {"encounter_id": str(encounter["id"]), "enemy_refs": refs}
            )
        if available_encounters:
            state["pending_encounters"] = available_encounters[1:]
            first_encounter = available_encounters[0]
            battle_text = self.engine.start_encounter(
                state,
                first_encounter["encounter_id"],
                first_encounter["enemy_refs"],
                defer_enemy_opening=True,
            )
            prefix = f'你来到【{name}】，灵异事件突然爆发！'
            return True, '\n'.join((part for part in (story_text, prefix, battle_text) if part))
        if next_index == len(nodes) - 1:
            state['phase'] = 'extraction'
            prefix = f'你抵达【{name}】，可以发送 `/鬼域 撤离`。'
            return True, '\n'.join((part for part in (story_text, route_note, prefix) if part))
        prefix = f'你前进到【{name}】。环境：{', '.join(node.get('tags', [])) or '普通'}。'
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
        return True, f'调查【{node.get('name', node['id'])}】：{clue}'

    def _extract(self, state: dict[str, Any], profile_id: str) -> tuple[bool, str, str | None]:
        if state.get('phase') != 'extraction':
            return (False, '只有到达操场出口后才能安全撤离。', None)
        domain = self.registry.get('domains', state['domain_id'], state['pack_id'], state['pack_version'])
        if not domain:
            return (False, '当前副本内容版本无法读取。', None)
        missing = missing_objectives(domain.data, state, profile_id)
        if missing:
            names = {goal['id']: goal.get('description', goal['id']) for goal in domain.data.get('goals', [])}
            return False, '撤离条件尚未完成：' + '；'.join((names.get(goal_id, goal_id) for goal_id in missing)), None
        state['phase'] = 'extracted'
        domain_name = str(domain.data.get('name', state['domain_id']))
        return True, f'你成功从{domain_name}撤离。本局捕获 {len(state.get('captured_ghost_ids', []))} 只鬼将按结算规则入档。', 'extracted'

    def _stories(self, run: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [entry.data for entry in self.registry.list_entries('stories', run['pack_id'], run['pack_version'])]

    def _current_location(self, state: Mapping[str, Any]) -> str:
        route = state.get('route', {})
        nodes = route.get('node_ids', [])
        index = int(route.get('node_index', -1))
        if 0 <= index < len(nodes):
            return str(nodes[index])
        return ''

    def dialogue_response(self, identity: Identity, character_name: str) -> GameResponse:
        run = self.repository.get_active_run(identity)
        profile = self.repository.get_profile(identity)
        if not run or not profile or run['kind'] != 'solo':
            return GameResponse('当前没有可交谈的单人副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群继续：群号 {run['group_id']}。')
        if run['state'].get('phase') != 'explore':
            return GameResponse('只有探索阶段可以与剧情人物交谈。')
        current_location = self._current_location(run['state'])
        character = self.registry.find_entry('characters', character_name, run['pack_id'], run['pack_version'])
        if character is None:
            needle = character_name.strip().casefold()
            matches = [
                entry
                for entry in self.registry.list_entries('characters', run['pack_id'], run['pack_version'])
                if entry.data.get('location_ref') == current_location
                and needle
                and (
                    needle in str(entry.data.get('id', '')).casefold()
                    or needle in str(entry.data.get('name', '')).casefold()
                )
            ]
            if len(matches) == 1:
                character = matches[0]
        if not character:
            return GameResponse('当前地点没有这个剧情人物。')
        text, choices = dialogue_view(character.data, run['state'], profile['profile_id'], current_location)
        buttons = tuple((self._action_button(identity, run, {'type': 'story_choice', 'character_id': character.data['id'], 'character_name': character.data.get('name', character.data['id']), 'choice_id': choice['id'], 'choice_label': choice['label']}, str(choice['label'])) for choice in choices[:5]))
        return GameResponse(text + ('\n选择一项对话会消耗 1 次当日行动。' if buttons else ''), buttons)

    def investigation_response(self, identity: Identity) -> GameResponse:
        run = self.repository.get_active_run(identity)
        profile = self.repository.get_profile(identity)
        if not run or not profile or run['kind'] != 'solo':
            return GameResponse('当前没有进行中的单人副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群继续：群号 {run["group_id"]}。')
        state = run['state']
        if state.get('phase') not in {'explore', 'extraction'}:
            return GameResponse('战斗期间不能调查地点。')
        location_id = self._current_location(state)
        text, choices = investigation_view(self._stories(run), state, profile['profile_id'], location_id)
        buttons = [
            self._action_button(
                identity, run,
                {"type": "investigate_approach", "scene_id": choice["scene_id"], "approach_id": choice["id"], "approach_label": choice["label"]},
                str(choice["label"]),
            )
            for choice in choices[:4]
        ]
        domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
        if domain:
            route_index = int(state.get('route', {}).get('node_index', 0))
            nodes = domain.data.get('nodes', [])
            if 0 <= route_index < len(nodes):
                evidence = state.get('shared', {}).get('exploration_evidence', {}).get(location_id, {})
                if int(evidence.get('clue_index', 0)) < len(nodes[route_index].get('clues', [])):
                    buttons.append(self._action_button(identity, run, {'type': 'investigate'}, '收集地点线索'))
        return GameResponse(text + '\n每项调查会消耗 1 次每日行动。', tuple(buttons[:5]))

    def response_after_action(self, identity: Identity, message: str) -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id or run['kind'] != 'solo':
            return GameResponse(message)
        state = run['state']
        profile = self.repository.get_profile(identity)
        player = state.get('players', {}).get(run['leader_profile_id'], {})
        unit_ids = set(player.get('ghost_unit_ids', []))
        owned_units = [
            unit for unit in state.get('ghost_units', [])
            if unit.get('unit_id') in unit_ids and unit.get('side') == 'friendly'
            and not unit.get('rebelled')
        ]
        all_deadlocked = bool(owned_units) and all(unit.get('deadlocked') for unit in owned_units)
        action_status = daily_status_line(profile['payload'], len(owned_units), all_deadlocked) if profile else ''
        if state.get('phase') == 'battle':
            response = self._battle_response(identity, run, message)
            action_cost_text = (
                ''
                if '死机尝试消耗' in message
                else '\n战斗指令消耗 1 次当日行动。'
            )
            return GameResponse(
                response.text + (f'\n{action_status}' + action_cost_text if action_status else ''),
                response.buttons,
            )
        if state.get('phase') == 'extraction':
            actions_left = remaining_actions(
                profile['payload'], len(owned_units), all_deadlocked
            ) if profile else 0
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            missing = missing_objectives(domain.data, state, run['leader_profile_id']) if domain else []
            goal_names = {
                str(goal.get('id', '')): str(goal.get('description', goal.get('id', '')))
                for goal in domain.data.get('goals', [])
            } if domain else {}
            objective_text = (
                '\n尚未完成：' + '；'.join(goal_names.get(item, item) for item in missing)
                + '\n可返回上一地点补查或交谈，再重新前往撤离点。'
                if missing else ''
            )
            if actions_left <= 0:
                rest_button = ButtonSpec('查看休息代价', 'prompt:solo:rest', input_command='/鬼域 休息')
                return GameResponse(
                    message + objective_text + '\n今日行动已用尽。发送 `/鬼域 休息` 查看过日影响并确认。',
                    (rest_button,),
                )
            action_id = self.repository.issue_action(identity, 'solo_action', {'run_id': run['run_id'], 'expected_version': run['version'], 'action': {'type': 'extract'}})
            buttons = []
            if int(state.get('route', {}).get('node_index', 0)) > 0:
                buttons.append(
                    self._action_button(identity, run, {'type': 'backtrack'}, '返回上一地点')
                )
            buttons.append(ButtonSpec('安全撤离', action_id, input_command='/鬼域 撤离'))
            return GameResponse(
                message + objective_text + '\n撤离会将本局成功捕获的鬼写入个人队伍。'
                + (f'\n{action_status}\n安全撤离消耗 1 次当日行动。' if action_status else ''),
                tuple(buttons),
            )
        actions_left = remaining_actions(
            profile['payload'], len(owned_units), all_deadlocked
        ) if profile else 0
        if actions_left <= 0:
            rest_button = ButtonSpec('查看休息代价', 'prompt:solo:rest', input_command='/鬼域 休息')
            return GameResponse(
                message + (f'\n{action_status}' if action_status else '')
                + '\n今日行动已用尽。休息会推进一天，未死机驭鬼复苏 +1、寿命减少 1 天。',
                (
                    ButtonSpec('查看今日简报', 'prompt:daily:event', input_command='/鬼域 今日'),
                    rest_button,
                    ButtonSpec('查看补给', 'prompt:solo:inventory', input_command='/鬼域 背包'),
                ),
            )
        buttons = [
            ButtonSpec('查看今日简报', 'prompt:daily:event', input_command='/鬼域 今日'),
            ButtonSpec('前进', 'prompt:solo:forward', input_command='/鬼域 前进'),
        ]
        if int(state.get('route', {}).get('node_index', 0)) > 0:
            buttons.append(
                self._action_button(identity, run, {'type': 'backtrack'}, '返回上一地点')
            )
        buttons.append(ButtonSpec('查看补给', 'prompt:solo:inventory', input_command='/鬼域 背包'))
        return GameResponse(
            message + (f'\n{action_status}\n前进、地点调查和对话选择各消耗 1 次当日行动。' if action_status else ''),
            tuple(buttons),
        )

    def _battle_response(self, identity: Identity, run: dict[str, Any], message: str) -> GameResponse:
        state = run['state']
        battle = state.get('battle', {})
        actor_id = battle.get('current_actor_id')
        buttons = []
        if actor_id == f'player:{run['leader_profile_id']}':
            player = state['players'][run['leader_profile_id']]
            inventory = player.get('inventory', {})
            for item_id, count in inventory.items():
                if not count > 0:
                    continue
                item = self.registry.get('items', item_id, run['pack_id'], run['pack_version'])
                if not item:
                    continue
                if not any((e.get('type') == 'heal' for e in item.data.get('effects', []))):
                    continue
                buttons.append(self._action_button(identity, run, {'type': 'item', 'item_id': item_id, 'item_name': item.data['name'], 'target_id': 'player'}, f'使用{item.data['name']}'))
                break
            buttons.append(self._action_button(identity, run, {'type': 'retreat'}, '尝试撤退'))
            return GameResponse(message + '\n请选择一次绝境行动。', tuple(buttons[:5]))
        actor = self._unit(state, str(actor_id))
        enemies = [u for u in state.get('ghost_units', []) if u.get('side') == 'enemy' if int(u.get('hp', 0)) > 0]
        if not actor or not enemies:
            return GameResponse(message)
        target = enemies[0]
        buttons.append(self._action_button(identity, run, {'type': 'attack', 'unit_id': actor['unit_id'], 'target_id': target['unit_id']}, f'攻击{target['name']}'))
        data = self._ghost_entry_for_unit(state, actor)
        skills = data.data.get('skills', []) if data else []
        if skills:
            buttons.append(self._action_button(identity, run, {'type': 'skill', 'unit_id': actor['unit_id'], 'skill_id': skills[0]['id'], 'skill_name': skills[0]['name'], 'target_id': target['unit_id']}, f'技能：{skills[0]['name']}'))
        buttons.append(self._action_button(identity, run, {'type': 'observe', 'unit_id': actor['unit_id'], 'target_id': target['unit_id']}, '观察规律'))
        player = state['players'][run['leader_profile_id']]
        ghost_data = self._ghost_entry_for_unit(state, target)
        controlled_count = len(player.get('ghost_unit_ids', []))
        max_slots = int(player.get('max_ghost_slots', state.get('max_ghost_slots', 2)))
        if ghost_data and capture_probability(ghost_data.data, int(target['hp']), int(target['max_hp']), 0, controlled_count, max_slots) is not None:
            buttons.append(self._action_button(identity, run, {'type': 'capture', 'unit_id': actor['unit_id'], 'target_id': target['unit_id']}, '尝试捕获'))
        buttons.append(self._action_button(identity, run, {'type': 'skip', 'unit_id': actor['unit_id']}, '防守并跳过'))
        return GameResponse(message, tuple(buttons[:5]))

    def _action_button(self, identity: Identity, run: dict[str, Any], action: dict[str, Any], label: str) -> ButtonSpec:
        action_id = self.repository.issue_action(identity, 'solo_action', {'run_id': run['run_id'], 'expected_version': run['version'], 'action': action})
        command = self._command_for_action(run, action)
        return ButtonSpec(label, action_id, input_command=command)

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

    def _progress_text(
        self,
        settlement: Mapping[str, Any] | None,
        state: Mapping[str, Any],
        profile_id: str,
        domain: Mapping[str, Any],
    ) -> str:
        if not settlement or settlement.get('duplicate'):
            return ''
        lines = ['本局回顾']
        route = state.get('route', {})
        node_ids = route.get('node_ids', [])
        node_index = min(max(0, int(route.get('node_index', 0))), max(0, len(node_ids) - 1))
        skipped_node_ids = {str(item) for item in route.get('skipped_node_ids', [])}
        visited_ids = {
            str(node_id)
            for node_id in node_ids[: node_index + 1]
            if str(node_id) not in skipped_node_ids
        }
        visited_names = [
            str(node.get('name', node.get('id', '')))
            for node in domain.get('nodes', [])
            if str(node.get('id', '')) in visited_ids
        ]
        player = state.get('players', {}).get(profile_id, {})
        result_label = '成功撤离' if settlement.get('completed') else str(state.get('phase', '已结束'))
        lines.append(f'结果：{result_label} · 行动 {int(player.get("actions_taken", 0))} 次 · 过日 {int(state.get("days_rested", 0))} 天')
        lines.append(f'路线：{' → '.join(visited_names) or '尚无地点记录'}')
        lines.append(
            f'终局状态：HP {player.get("hp", 0)}/{player.get("max_hp", 0)}，'
            f'SAN {player.get("san", 0)}/{player.get("max_san", 0)}，'
            f'发现规律 {len(player.get("discovered_rules", []))} 条'
        )
        captured_ids = settlement.get('captures', [])
        captured_names = [
            self._ghost_name(str(state.get('pack_id', '')), str(state.get('pack_version', '')), str(ghost_id))
            for ghost_id in captured_ids
        ]
        lines.append(f'捕获：{'、'.join(captured_names) if captured_names else '0只'}')
        rewards = settlement.get('rewards', [])
        if rewards:
            reward_text = '、'.join(
                f'{("魂晶" if reward.get("resource") == "soul_shards" else reward.get("resource", "奖励"))} '
                f'+{int(reward.get("amount", 0))}'
                for reward in rewards
            )
            lines.append(f'奖励：{reward_text}')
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
                    str(state.get('pack_id', '')),
                    str(state.get('pack_version', '')),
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
            lines.append('实际关系变化：' + '、'.join(relation_text))
        for domain_id in settlement.get('unlocked_domains', []):
            name = str(domain_id)
            for entry in self.registry.entries.values():
                if entry.content_type != 'domains':
                    continue
                if not entry.data.get('id') == domain_id:
                    continue
                name = str(entry.data.get('name', domain_id))
                break
            lines.append(f'🔓 解锁新章节：【{name}】')
        ending = settlement.get('ending')
        if isinstance(ending, Mapping):
            lines.append(f'\n【{ending.get('title', '结局')}】\n{ending.get('text', '')}')
        epilogue = settlement.get('epilogue')
        if isinstance(epilogue, Mapping):
            lines.append(f'\n【副本收尾·{epilogue.get('title', '支线')}】\n{epilogue.get('text', '')}')
        if lines:
            return '\n' + '\n'.join(lines)
        return ''

    def _ghost_entry_for_unit(self, state: Mapping[str, Any], unit: Mapping[str, Any]):
        return self.registry.get(
            'ghosts',
            str(unit.get('ghost_id', '')),
            str(unit.get('ghost_pack_id') or state['pack_id']),
            str(unit.get('ghost_pack_version') or state['pack_version']),
        )

    def _ghost_name(self, pack_id: str, version: str, ghost_id: str) -> str:
        entry = self.registry.get('ghosts', ghost_id, pack_id, version)
        if entry:
            return entry.data.get('name', ghost_id)
        return ghost_id

    @staticmethod
    def _unit(state: Mapping[str, Any], unit_id: str) -> dict[str, Any] | None:
        return next((unit for unit in state.get('ghost_units', []) if unit.get('unit_id') == unit_id), None)

    def abandon_button(self, identity: Identity, run: dict[str, Any]) -> ButtonSpec:
        action_id = self.repository.issue_action(identity, 'confirm_abandon_solo', {'run_id': run['run_id'], 'expected_version': run['version']})
        return ButtonSpec('确认放弃本局', action_id)

    def confirm_abandon(self, identity: Identity, action_id: str) -> ActionResult:
        def abandon_in(connection: sqlite3.Connection, payload: dict[str, Any]) -> ActionResult:
            run = self.repository.run_snapshot_in(connection, str(payload.get('run_id', '')))
            profile = self.repository.profile_in(connection, identity)
            if not run or not profile:
                return ActionResult(False, '副本或个人档案不存在。')
            if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
                return ActionResult(False, '只能在发起副本的群聊中操作。')
            if run['version'] != payload.get('expected_version'):
                return ActionResult(False, '副本状态已变化，请重新查看后再操作。')
            if run['kind'] != 'solo' or run['leader_profile_id'] != profile['profile_id']:
                return ActionResult(False, '只有本局单人副本的所有者可以放弃。')
            if run['status'] not in {'lobby', 'active'}:
                return ActionResult(False, '副本已经结束。')
            state = run['state']
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            if domain:
                campaign_payload = dict(profile['payload'])
                settle_profile(campaign_payload, state, profile['profile_id'], domain.data, 'abandoned', run['run_id'], True)
                self.repository.save_profile_payload_in(connection, profile['profile_id'], campaign_payload)
            connection.execute("UPDATE runs SET status = 'abandoned', state_json = ?, version = version + 1, updated_at = strftime('%s','now') WHERE run_id = ?", (self.repository._dump(state), run['run_id']))
            connection.execute('UPDATE run_members SET is_active = 0 WHERE run_id = ?', (run['run_id'],))
            return ActionResult(True, '已放弃本局；已发现规律写入图鉴，临时捕获与通关奖励不转入档案。')

        return self.repository.perform_action(identity, action_id, 'confirm_abandon_solo', abandon_in)

    def _battle_status_text(self, run: dict[str, Any]) -> str:
        state = run['state']
        battle = state.get('battle', {})
        actor_id = battle.get('current_actor_id')
        actor = self._unit(state, str(actor_id)) if actor_id and not str(actor_id).startswith('player:') else None
        player = state.get('players', {}).get(run['leader_profile_id'], {})
        enemies = [unit for unit in state.get('ghost_units', []) if unit.get('side') == 'enemy' if int(unit.get('hp', 0)) > 0]
        enemy_text = '、'.join((f'{unit['name']} {unit['hp']}/{unit['max_hp']} HP' for unit in enemies)) or '无'
        turn = '绝境选择' if str(actor_id).startswith('player:') else f'轮到【{actor['name']}】（忠诚度 {actor.get('loyalty', 0):.0f}）' if actor else '战斗正在结算'
        owned = [unit for unit in state.get('ghost_units', []) if unit.get('side') == 'friendly' if unit.get('owner_profile_id') == run['leader_profile_id']]
        top = max(owned, key=(lambda unit: int(unit.get('recovery', 0))), default={})
        recovery = (
            '已死机'
            if top.get('deadlocked')
            else f'{int(top.get('recovery', 0))}/{DEFAULT_CONFIG.collapse_threshold}'
        )
        return f'\n{turn}。你 HP {player.get('hp', 0)}/{player.get('max_hp', 0)}、SAN {player.get('san', 0)}/{player.get('max_san', 0)}、最高复苏 {recovery}；敌方：{enemy_text}。'

    @staticmethod
    def _unit(state: dict[str, Any], unit_id: str) -> dict[str, Any] | None:
        return next((unit for unit in state.get('ghost_units', []) if unit.get('unit_id') == unit_id), None)


