from __future__ import annotations
import hashlib
import time
from typing import Any
from ..engine.campaign import difficulty_is_unlocked
from ..engine.ghost_control import (
    resolve_owned_ghost_entry,
    stored_deadlocked_ghost_ids,
    stored_ghost_recovery,
)
from ..engine.models import (ActionResult, ButtonSpec, GameResponse, Identity)
from ..engine.daily import initialize as initialize_daily
from ..engine.daily import status_line as daily_status_line
from ..engine.daily import summary as daily_summary
from ..engine.daily import remaining as daily_remaining
from ..engine.events import ensure_daily_event, event_choice_view
from ..engine.story import investigation_view
from ..engine.campaign import difficulty_summary, prior_case_clue_summary
from ..engine.progression import (LEGACY_NAMES, domain_available, rank_for, unlock_requirements)
from ..engine.recovery import DEFAULT_CONFIG, lifespan_label
from ..modes.party_run import PartyRunService
from ..modes.solo_run import SoloRunService
from ..storage.repository import GameRepository
_GROUP_ONLY_COMMANDS = {'准备', '出战', '加入', '离队', '开始任务'}

class CommandHandler:
    def __init__(self, repository: GameRepository, registry: Any, solo_runs: SoloRunService, party_runs: PartyRunService):
        self.repository = repository
        self.registry = registry
        self.solo_runs = solo_runs
        self.party_runs = party_runs

    @staticmethod
    def _supports_callback_buttons(identity: Identity) -> bool:
        platform = identity.adapter_name.casefold()
        return 'onebot' not in platform and 'aiocqhttp' not in platform

    def dispatch(self, identity: Identity, command: str, argument: str='') -> GameResponse:
        handlers = {'帮助': self.help, '开始': self.recruit, '开局': self.open_run, '委托': self.contracts, '商店': self.shop, '购买': self.purchase, '状态': self.status, '今日': self.daily_event, '事件': self.daily_event, '案件': self.cases, '记忆': self.memory_book, '线索簿': self.clue_book, '加入': self.join, '准备': self.ready, '开始任务': self.start_party, '离队': self.leave, '放弃': self.abandon, '前进': self.forward, '返回': self.backtrack, '调查': self.investigate, '交谈': self.talk, '选择': self.choose, '图鉴': self.journal, '编队': self.formation, '出战': self.select_ghost, '观察': self.observe, '指挥': self.command_ghost, '使用': self.use_item, '捕获': self.capture, '护主': self.guard, '跳过': self.skip, '死机': self.deadlock, '休息': self.rest, '撤退': self.retreat, '撤离': self.extract, '背包': self.inventory, '章节': self.chapters, '存档': self.save}
        handler = handlers.get(command)
        if handler is None:
            return GameResponse('未识别的指令。发送 `/鬼域 帮助` 查看可用指令。')
        if command in _GROUP_ONLY_COMMANDS and not identity.group_id:
            return GameResponse('组队指令仅支持群聊；私聊可以使用总部、委托和单人副本指令。')
        return handler(identity, argument.strip())

    @staticmethod
    def help(_identity: Identity, _argument: str='') -> GameResponse:
        return GameResponse('鬼域求生\n/鬼域 开始 — 接受总部招募并永久获得一只随机初始驭鬼；/鬼域 开始 恢复 — 有出战驭鬼达到复苏失控阈值时申请替换招募\n/鬼域 章节 — 查看主线章节、解锁状态与可选势力副本\n/鬼域 存档 — 查看档案、人物关系、代号评定、通关进度与结局\n/鬼域 委托 [副本名] — 查看下一章委托或指定副本的难度、补给和解锁情况\n/鬼域 开局 <副本名> [单人|团队] [普通|困难] — 开始委托\n/鬼域 今日 — 查看当日总部简报和选项\n/鬼域 今日 跳过 — 跳过当日简报，不消耗行动\n/鬼域 事件 <中文选项> — 处理总部简报并消耗行动\n/鬼域 案件 [编号] — 查看最近副本结算记录\n/鬼域 记忆 [编号] — 回看最近总部简报选择及结果\n/鬼域 线索簿 — 回看已发现的线索和规律\n/鬼域 前进 — 沿副本路线探索并触发遭遇\n/鬼域 返回 — 消耗 1 次当日行动返回上一地点并补查\n/鬼域 调查 — 查看当前地点的调查方式\n/鬼域 调查 方式 <中文调查方式> — 执行一种调查\n/鬼域 调查 线索 — 收集当前地点的普通线索\n/鬼域 交谈 <人物名>、选择 <人物名> <中文选项> — 推进分支剧情和人物关系\n/鬼域 图鉴 [驭鬼名|规律ID] — 查看已发现规律及其线索/反制详情\n/鬼域 编队 [加入|移除 <驭鬼名>] — 查看或调整下一局出战驭鬼\n/鬼域 商店、购买 槽位 — 查看或扩展驭鬼槽位\n/鬼域 状态、背包 — 查看档案和本局状态\n/鬼域 观察 [鬼名] — 调查敌鬼规律\n/鬼域 指挥 1 攻击 [鬼名] — 命令当前行动鬼攻击\n/鬼域 指挥 1 技能 [技能名] [鬼名] — 命令使用技能\n/鬼域 指挥 1 护送后撤 — 拉开与病鬼的距离；护主、跳过也可直接下令\n/鬼域 使用 <道具> [目标]、捕获 <鬼名> [坟土|棺材钉]\n/鬼域 休息 — 查看过日影响；确认后推进一天，未死机驭鬼复苏 +1，寿命减少 1 天\n/鬼域 休息 确认 — 确认查看到的过日代价并推进一天\n/鬼域 撤退 — 战斗中尝试撤离；到达撤离点后用 `/鬼域 撤离`\n/鬼域 加入 [邀请码]、出战 <已拥有鬼名>（可多选；`出战 移除 <鬼名>`移除）、准备、开始任务 — 团队大厅\n/鬼域 离队、放弃 — 需要二次确认\n团队副本中各队员的档案、行动和人物关系独立，地点、线索和案件经历由队伍共享。')

    def recruit(self, identity: Identity, _argument: str='') -> GameResponse:
        argument = _argument.strip()
        if argument not in {'', '恢复'}:
            return GameResponse('格式：`/鬼域 开始`，或档案完全失控时发送 `/鬼域 开始 恢复`。')
        result = self.solo_runs.recruit(
            identity, recovery_recruitment=argument == '恢复'
        )
        if not result.ok:
            return GameResponse(result.message)
        active_run = self.repository.get_active_run(identity)
        domain = self.registry.find_domain('七中学校') if result.ok and not active_run else None
        description = (
            difficulty_summary(
                domain.data,
                'normal',
                self.registry,
                domain.pack_id,
                domain.version,
                mode='solo',
            )
            if domain and 'solo' in domain.data.get('supported_modes', [])
            else ''
        )
        buttons = ()
        if description and self._supports_callback_buttons(identity):
            buttons = (
                self.solo_runs.mode_button(
                    identity,
                    domain.data,
                    domain.pack_id,
                    domain.version,
                    'normal',
                ),
            )
        if buttons:
            return GameResponse(f'✅ {result.message}\n{description}', buttons)
        lines = [f'✅ {result.message}']
        if description:
            lines.append(description)
        if identity.group_id:
            lines.append('➡️ 下一步建议：发送 `/鬼域 委托` 查看难度，再选择单人或团队处理。')
            if not self._supports_callback_buttons(identity):
                lines.append('纯文字开局：`/鬼域 开局 七中学校 单人 普通`。')
        else:
            lines.append('➡️ 下一步建议：私聊发送 `/鬼域 委托`，查看并开始单人委托。')
            if not self._supports_callback_buttons(identity):
                lines.append('也可直接发送 `/鬼域 开局 七中学校` 开始普通单人副本。')
        return GameResponse('\n'.join(lines))

    def open_run(self, identity: Identity, request: str='七中学校') -> GameResponse:
        active = self.repository.get_active_run(identity)
        if active:
            if active['adapter_id'] != identity.adapter_id or active['group_id'] != identity.group_id:
                return GameResponse(f'你已有进行中的副本，请回发起群继续：群号 {active['group_id']}。')
            return self._run_status(identity, active)
        profile = self.repository.get_profile(identity)
        if not profile or not profile['payload'].get('owned_ghost_ids'):
            return GameResponse('请先发送 `/鬼域 开始` 接受总部招募并获得初始驭鬼。')
        parts = request.split()
        difficulty_names = {'普通': 'normal', 'normal': 'normal', '困难': 'hard', 'hard': 'hard'}
        mode_names = {'单人': 'solo', 'solo': 'solo', '团队': 'party', 'party': 'party'}
        requested_difficulty = None
        requested_mode = None
        for _ in range(2):
            if not parts:
                break
            final = parts[-1].casefold()
            if requested_difficulty is None and final in difficulty_names:
                requested_difficulty = difficulty_names[final]
            elif requested_mode is None and final in mode_names:
                requested_mode = mode_names[final]
            else:
                break
            parts.pop()
        domain_name = ' '.join(parts) or '七中学校'
        domain = self.registry.find_domain(domain_name)
        if not domain:
            return GameResponse(f'暂未找到副本 `{domain_name}`。发送 `/鬼域 委托` 查看可用委托。')
        if not domain_available(profile['payload'], domain.data):
            required = [self._domain_name(item) for item in unlock_requirements(domain.data)]
            clues_required = int(domain.data.get('unlock', {}).get('requires_clues', 0) or 0)
            if clues_required:
                clues_found = len(profile['payload'].get('legacy_clues', []))
                return GameResponse(f'`{domain.data.get('name', domain_name)}` 需要收集七老遗留线索至少 {clues_required} 条（当前 {clues_found} 条）。')
            return GameResponse(f'`{domain.data.get('name', domain_name)}` 尚未解锁。请先通关：{'、'.join(required) or '前置章节'}。发送 `/鬼域 章节` 查看进度。')
        levels = domain.data.get('difficulty_levels') or {'normal': {'unlocked_by_default': True}}
        selected_levels = [requested_difficulty] if requested_difficulty else list(levels)
        unlocked = [level for level in selected_levels if level in levels if difficulty_is_unlocked(profile['payload'], domain.data, level)]
        if requested_difficulty and requested_difficulty not in unlocked:
            return GameResponse(f'`{requested_difficulty}` 难度尚未解锁。发送 `/鬼域 委托` 查看解锁进度。')
        if not unlocked:
            return GameResponse('当前没有已解锁的委托难度。发送 `/鬼域 章节` 查看进度。')
        if not identity.group_id:
            if requested_mode == 'party':
                return GameResponse('团队副本需要在 QQ 群中开局；私聊仅支持单人副本。')
        if not identity.group_id and requested_mode is None and not self._supports_callback_buttons(identity):
            requested_mode = 'solo'
        supported_modes = domain.data.get('supported_modes', [])
        if requested_mode and requested_difficulty is None:
            if requested_mode not in supported_modes:
                return GameResponse('当前副本不支持所选处理方式。')
            mode_label = '单人' if requested_mode == 'solo' else '团队'
            service = self.solo_runs if requested_mode == 'solo' else self.party_runs
            mode_buttons = tuple(
                service.mode_button(
                    identity,
                    domain.data,
                    domain.pack_id,
                    domain.version,
                    level,
                )
                for level in unlocked
            ) if self._supports_callback_buttons(identity) else ()
            summaries = '\n'.join(
                f"{'普通' if level == 'normal' else '困难' if level == 'hard' else level}："
                f"{difficulty_summary(domain.data, level, self.registry, domain.pack_id, domain.version, mode=requested_mode)}"
                for level in unlocked
            )
            prompt = (
                f'选择{domain.data.get("name", domain_name)}{mode_label}委托难度。\n'
                f'{summaries}'
            )
            if mode_buttons:
                return GameResponse(prompt, mode_buttons)
            fallback_commands = [
                f"`/鬼域 开局 {domain.data.get('name', domain_name)} {mode_label} "
                f"{'普通' if level == 'normal' else '困难' if level == 'hard' else level}`"
                for level in unlocked
            ]
            return GameResponse(prompt + '\n文字开局：' + '；'.join(fallback_commands))
        if requested_mode:
            if requested_mode == 'solo' and 'solo' in supported_modes:
                run_service, action = self.solo_runs, 'select_solo'
            elif requested_mode == 'party' and 'party' in supported_modes:
                run_service, action = self.party_runs, 'create_party'
            else:
                return GameResponse('当前副本不支持所选处理方式或难度。')
            action_id = self.repository.issue_action(identity, action, {'domain_id': domain.data['id'], 'pack_id': domain.pack_id, 'pack_version': domain.version, 'difficulty': unlocked[0]})
            result = run_service.create(identity, action_id)
            if not result.ok:
                return GameResponse(result.message)
            description = difficulty_summary(
                domain.data,
                unlocked[0],
                self.registry,
                domain.pack_id,
                domain.version,
                mode=requested_mode,
            )
            if requested_mode == 'solo':
                prior_clues = prior_case_clue_summary(
                    profile['payload'], domain.data, self.registry
                )
                text = result.message + f'\n{description}'
                if prior_clues:
                    text += f'\n{prior_clues}'
                return self.solo_runs.response_after_action(identity, text)
            return GameResponse(result.message + f'\n{description}')
        can_use_buttons = self._supports_callback_buttons(identity)
        buttons = []
        if can_use_buttons:
            for level in unlocked:
                if 'solo' in domain.data.get('supported_modes', []):
                    buttons.append(self.solo_runs.mode_button(identity, domain.data, domain.pack_id, domain.version, level))
                if not identity.group_id:
                    continue
                if 'party' in domain.data.get('supported_modes', []):
                    buttons.append(self.party_runs.mode_button(identity, domain.data, domain.pack_id, domain.version, level))
        if not buttons:
            if can_use_buttons:
                return GameResponse('当前没有可用处理模式或已解锁的委托难度。')
        summaries = '\n'.join(
            f"{label}：{difficulty_summary(domain.data, level, self.registry, domain.pack_id, domain.version, mode='solo' if not identity.group_id else None)}"
            for level in unlocked
            for label in [('普通' if level == 'normal' else '困难' if level == 'hard' else level)]
        )
        prompt = f'选择{domain.data.get('name', domain_name)}委托的处理方式与难度。\n{summaries}'
        if buttons:
            return GameResponse(prompt, tuple(buttons[:5]))
        fallback_commands = []
        for level in unlocked:
            level_label = '普通' if level == 'normal' else '困难' if level == 'hard' else level
            if 'solo' in supported_modes:
                fallback_commands.append(
                    f"`/鬼域 开局 {domain.data.get('name', domain_name)} 单人 {level_label}`"
                )
            if identity.group_id and 'party' in supported_modes:
                fallback_commands.append(
                    f"`/鬼域 开局 {domain.data.get('name', domain_name)} 团队 {level_label}`"
                )
        if not fallback_commands:
            return GameResponse('当前没有可用处理模式或已解锁的委托难度。')
        return GameResponse(prompt + '\n文字开局：' + '；'.join(fallback_commands))

    def contracts(self, identity: Identity, argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始` 招募初始驭鬼。')

        if argument.strip():
            domain = self.registry.find_domain(argument.strip())
        else:
            profile_payload = profile['payload']
            domains = self._latest_domains()
            main_domains = sorted(
                (
                    item
                    for item in domains
                    if not item.get('unlock', {}).get('optional')
                ),
                key=lambda item: int(item.get('chapter', 999)),
            )
            completed = {
                str(domain_id)
                for domain_id in profile_payload.get('completed_domains', [])
            }
            selected_domain = next(
                (
                    item
                    for item in main_domains
                    if str(item.get('id', '')) not in completed
                    and domain_available(profile_payload, item)
                ),
                None,
            )
            if selected_domain is None:
                optional_domains = sorted(
                    (
                        item
                        for item in domains
                        if item.get('unlock', {}).get('optional')
                        and domain_available(profile_payload, item)
                    ),
                    key=lambda item: (
                        int(item.get('chapter', 999)),
                        str(item.get('id', '')),
                    ),
                )
                selected_domain = next(
                    (
                        item
                        for item in optional_domains
                        if str(item.get('id', '')) not in completed
                    ),
                    optional_domains[0] if optional_domains else None,
                )
            domain = (
                self.registry.find_domain(str(selected_domain.get('id', '')))
                if selected_domain
                else None
            )
        if not domain:
            if argument.strip():
                return GameResponse(
                    f'暂未找到副本 `{argument.strip()}`。发送 `/鬼域 章节` 查看主线与可选副本。'
                )
            return GameResponse('目前没有可进入的委托。发送 `/鬼域 章节` 查看通关进度与可选副本。')
        if not domain_available(profile['payload'], domain.data):
            clues_required = int(
                domain.data.get('unlock', {}).get('requires_clues', 0) or 0
            )
            if clues_required:
                clues_found = len(profile['payload'].get('legacy_clues', []))
                return GameResponse(
                    f'`{domain.data.get("name", argument.strip())}` 需要至少 {clues_required} 条七老遗留线索（当前 {clues_found} 条）。'
                )
            required = [
                self._domain_name(item)
                for item in unlock_requirements(domain.data)
            ]
            return GameResponse(
                f'`{domain.data.get("name", argument.strip())}` 尚未解锁。请先通关：'
                f'{"、".join(required) or "前置章节"}。'
            )
        resources = profile['payload'].get('campaign_resources', {})
        domain_name = str(domain.data.get('name', domain.data.get('id', '未知副本')))
        lines = [
            f'📋 总部委托｜{domain_name}',
            '━━━━━━━━━━━━',
            f'💎 魂晶：{int(resources.get("soul_shards", 0))}',
            '',
        ]
        buttons = []
        unlocked_levels = []
        for level in (domain.data.get('difficulty_levels') or {}):
            unlocked = difficulty_is_unlocked(profile['payload'], domain.data, level)
            label = '普通' if level == 'normal' else '困难' if level == 'hard' else level
            marker = '✅' if unlocked else '🔒'
            status = '已解锁' if unlocked else '未解锁'
            description = difficulty_summary(
                domain.data,
                level,
                self.registry,
                domain.pack_id,
                domain.version,
                mode='solo' if not identity.group_id else None,
            )
            lines.extend((f'【{marker} {label}委托｜{status}】', description, ''))
            if not unlocked:
                continue
            unlocked_levels.append(level)
            if not self._supports_callback_buttons(identity):
                continue
            if 'solo' in domain.data.get('supported_modes', []):
                buttons.append(self.solo_runs.mode_button(identity, domain.data, domain.pack_id, domain.version, level))
            if not identity.group_id:
                continue
            if 'party' not in domain.data.get('supported_modes', []):
                continue
            buttons.append(self.party_runs.mode_button(identity, domain.data, domain.pack_id, domain.version, level))
            continue
        if buttons:
            return GameResponse('\n'.join(lines), tuple(buttons[:5]))
        lines.append('➡️ 建议下一步')
        if not unlocked_levels:
            lines.append('当前没有已解锁的委托难度。发送 `/鬼域 章节` 查看进度。')
            return GameResponse('\n'.join(lines))

        modes = []
        if 'solo' in domain.data.get('supported_modes', []):
            modes.append(('solo', '单人'))
        if identity.group_id and 'party' in domain.data.get('supported_modes', []):
            modes.append(('party', '团队'))
        if self._supports_callback_buttons(identity):
            lines.append('当前没有可用的模式按钮。')
            return GameResponse('\n'.join(lines))
        else:
            command_options = [
                f"`/鬼域 开局 {domain_name} {mode_label} "
                f"{'普通' if level == 'normal' else '困难' if level == 'hard' else level}`"
                for level in unlocked_levels
                for _mode_id, mode_label in modes
            ]
            if command_options:
                lines.append('文字开局：' + '；'.join(command_options))
            else:
                lines.append('当前副本没有适用于此会话的处理模式。')
        return GameResponse('\n'.join(lines), tuple(buttons[:5]))

    def shop(self, identity: Identity, _argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始`。')
        payload = profile['payload']
        resources = payload.get('campaign_resources', {})
        shards = int(resources.get('soul_shards', 0))
        slots = max(1, int(payload.get('max_ghost_slots', 2)))
        lines = ['🏪 总部商店', '━━━━━━━━━━━━', f'💎 魂晶：{shards}', f'驭鬼槽位扩展：6 魂晶/次（当前 {slots}/6）']
        lines.append('魂晶获取：符合结算资格时，每章节普通/困难首通各一次；部分剧情选择另有奖励。重复通关不重复领取。')
        if slots >= 6:
            lines.append('槽位已达上限。')
            return GameResponse('\n'.join(lines))
        if shards < 6:
            lines.append('魂晶不足；积累到 6 枚即可购买。')
            return GameResponse('\n'.join(lines))
        button = ButtonSpec('扩展驭鬼槽位', 'prompt:shop:ghost-slot', input_command='/鬼域 购买 槽位')
        if self._supports_callback_buttons(identity):
            return GameResponse('\n'.join(lines), (button,))
        lines.append('发送 `/鬼域 购买 槽位` 扩展一个出战槽位。')
        return GameResponse('\n'.join(lines))

    def purchase(self, identity: Identity, item: str='') -> GameResponse:
        if not identity.message_id:
            return GameResponse('当前适配器未提供稳定消息编号，暂不能安全处理购买；请稍后重试。')
        if item.strip().casefold() not in {'槽位', 'ghost_slot'}:
            return GameResponse('当前可购买：`/鬼域 购买 槽位`（6 魂晶，驭鬼槽位上限为 6）。')
        message_key = identity.message_id
        action_id = hashlib.sha256(
            f'shop:{identity.adapter_id}:{identity.user_id}:{identity.group_id}:{message_key}:ghost-slot'.encode()
        ).hexdigest()
        self.repository.issue_action(identity, 'shop_purchase', {'item_id': 'ghost_slot'}, action_id=action_id)

        def purchase_in(connection, _payload):
            if self.repository.active_run_in(connection, identity):
                return ActionResult(False, '副本进行中不能购买或调整驭鬼槽位。')
            profile = self.repository.profile_in(connection, identity)
            if not profile:
                return ActionResult(False, '尚未建立总部档案。先发送 `/鬼域 开始`。')
            payload = dict(profile['payload'])
            slots = max(1, int(payload.get('max_ghost_slots', 2)))
            if slots >= 6:
                return ActionResult(False, '驭鬼槽位已达上限（6）。')
            resources = dict(payload.get('campaign_resources', {}))
            shards = int(resources.get('soul_shards', 0))
            if shards < 6:
                return ActionResult(False, f'魂晶不足：需要 6，目前只有 {shards}。')
            resources['soul_shards'] = shards - 6
            payload['campaign_resources'] = resources
            payload['max_ghost_slots'] = slots + 1
            self.repository.save_profile_payload_in(connection, profile['profile_id'], payload)
            return ActionResult(True, f'购买成功：驭鬼槽位提升至 {slots + 1}/6，剩余魂晶 {shards - 6}。')

        result = self.repository.perform_action(identity, action_id, 'shop_purchase', purchase_in)
        suffix = '（本次请求已处理，未重复扣费。）' if result.replayed else ''
        if result.ok and self._supports_callback_buttons(identity):
            button = ButtonSpec('调整出战编队', 'prompt:formation:view', input_command='/鬼域 编队')
            return GameResponse(result.message + suffix, (button,))
        if result.ok:
            return GameResponse(result.message + suffix + '\n下一步：发送 `/鬼域 编队` 调整出战驭鬼。')
        return GameResponse(result.message + suffix)

    def chapters(self, identity: Identity, _argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始` 接受招募。')
        payload = profile['payload']
        completed = payload.get('completed_domains', [])
        domains = self._latest_domains()
        main = [item for item in domains if not item.get('unlock', {}).get('optional')]
        side = [item for item in domains if item.get('unlock', {}).get('optional')]
        lines = ['📖 主线章节', '━━━━━━━━━━━━']
        for index, domain in enumerate(sorted(main, key=(lambda item: int(item.get('chapter', 999)))), start=1):
            domain_id = str(domain.get('id', ''))
            if domain_id in completed:
                marker = '✅'
            elif domain_available(payload, domain):
                marker = '🔓'
            else:
                marker = '🔒'
            lines.append(f'{marker} {index}. {domain.get('name', domain_id)}')
            if marker == '🔒':
                required = [self._domain_name(item) for item in unlock_requirements(domain)]
                lines.append(f'　需通关：{'、'.join(required) or '前置章节'}')
        if side:
            lines.extend(['', '🗂 可选副本（部分副本有解锁条件）', '━━━━━━━━━━━━'])
            for domain in side:
                domain_id = str(domain.get('id', ''))
                marker = '✅' if domain_available(payload, domain) else '🔒'
                lines.append(f'{marker} · {domain.get('name', domain_id)}')
                clues_required = int(domain.get('unlock', {}).get('requires_clues', 0) or 0)
                if clues_required and marker == '🔒':
                    clues_found = len(payload.get('legacy_clues', []))
                    lines.append(f'　需收集七老遗留线索：{clues_found}/{clues_required}')
        completed_main = sum(str(domain.get('id', '')) in completed for domain in main)
        lines.extend(['', f'当前代号：{rank_for(payload)}｜已通关 {completed_main}/{len(main)}', '➡️ 下一步：`/鬼域 开局 <章节名> 单人 普通`，或 `/鬼域 存档` 查看档案。'])
        return GameResponse('\n'.join(lines))

    def save(self, identity: Identity, _argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始` 接受招募。')
        payload = profile['payload']
        resources = payload.get('campaign_resources', {})
        owned = payload.get('owned_ghost_ids', [])
        ghost_names = [self._ghost_name(ghost_id) for ghost_id in owned]
        active = payload.get('active_ghost_ids')
        if not isinstance(active, list) or not active:
            active = [str(payload.get('starter_ghost_id', owned[0]))] if owned else []
        active_names = [self._ghost_name(ghost_id) for ghost_id in active]
        deadlocked_names = [
            self._ghost_name(str(ghost_id))
            for ghost_id in payload.get('deadlocked_ghost_ids', [])
        ]
        max_slots = max(1, min(6, int(payload.get('max_ghost_slots', 2))))
        domains = [item for item in self._latest_domains() if not item.get('unlock', {}).get('optional')]
        completed = payload.get('completed_domains', [])
        completed_main = sum(str(domain.get('id', '')) in completed for domain in domains)
        lines = ['🗂 个人存档', '━━━━━━━━━━━━', f'档案号：{profile['profile_id'][:8]}（{profile['adapter_name']}）', f'代号评定：{rank_for(payload)}', f'魂晶：{int(resources.get('soul_shards', 0))}', f'永久驭鬼：{'、'.join(ghost_names) or '无'}', f'当前编队（{len(active)}/{max_slots}）：{'、'.join(active_names) or '无'}', f'规律图鉴：{len(payload.get('discovered_rules', []))} 条', f'已通关：{completed_main}/{len(domains)}']
        relation_lines = self._profile_relation_lines(payload)
        if relation_lines:
            lines.extend(
                [
                    '人物关系（戒备、观望、信任）',
                    '戒备低于 50；观望为 50 至个人信任门槛前；达到门槛为信任。',
                    *relation_lines,
                ]
            )
        if deadlocked_names:
            lines.append('永久死机驭鬼：' + '、'.join(deadlocked_names))
        started = float(payload.get('lifespan_started_at', profile.get('created_at', time.time())))
        total = int(payload.get('lifespan_days', 90))
        elapsed_real_days = int(max(0.0, time.time() - started) // 86400)
        passed_days = max(0, int(payload.get('passed_days', 0) or 0))
        remaining = max(0, total - elapsed_real_days - passed_days)
        lines.append(f'剩余寿命：{lifespan_label(remaining)}（{remaining} 天 / 上限 {lifespan_label(total)}）')
        stored_deadlocked = set(payload.get('deadlocked_ghost_ids', []))
        all_deadlocked = bool(owned) and all(
            ghost_id in stored_deadlocked for ghost_id in owned
        )
        lines.append(
            f'今日行动：{daily_summary(payload, len(owned), all_deadlocked)}'
        )
        abilities = payload.get('unlocked_abilities', [])
        if abilities:
            names = [LEGACY_NAMES.get(str(item), str(item)) for item in abilities]
            lines.append(f'七老传承：{'、'.join(names)}')
        ending = payload.get('ending')
        if isinstance(ending, dict):
            lines.append(f'结局：{ending.get('title', '结局')}（已达成）')
        lines.extend(['', '存档保存在本地 SQLite，可随时使用 `/鬼域 状态` 查看当前进度。'])
        return GameResponse('\n'.join(lines))

    def _latest_domains(self) -> list[dict[str, Any]]:
        latest = {}
        for entry in self.registry.entries.values():
            if entry.content_type != 'domains':
                continue
            domain_id = str(entry.data.get('id', ''))
            key = tuple((int(part) for part in entry.version.lstrip('v').split('.') if part.isdigit())) or (0,)
            current = latest.get(domain_id)
            if current is None or key > current[0]:
                latest[domain_id] = key, entry.data
        return [data for _key, data in latest.values()]

    def _domain_name(self, domain_id: str) -> str:
        for domain in self._latest_domains():
            if str(domain.get('id', '')) == str(domain_id):
                return str(domain.get('name', domain_id))
        return str(domain_id)

    def _ghost_name(self, ghost_id: str) -> str:
        for entry in self.registry.entries.values():
            if entry.content_type != 'ghosts':
                continue
            if entry.data.get('id') == ghost_id:
                return str(entry.data.get('name', ghost_id))
        return str(ghost_id)

    def _relation_name(self, relation_key: str) -> str:
        event_relation_names = {
            'hq_dispatcher': '总部联络员',
            'shelter_keeper': '安置点值守者',
        }
        if relation_key in event_relation_names:
            return event_relation_names[relation_key]

        relation_parts = relation_key.rsplit(':', 2)
        if (
            len(relation_parts) == 3
            and relation_parts[2].startswith('v')
            and relation_parts[2][1:].isdigit()
        ):
            pack_id, character_id, _schema_version = relation_parts
        else:
            pack_id = ''
            character_id = relation_key

        candidates = [
            entry
            for entry in self.registry.entries.values()
            if entry.content_type == 'characters'
            and str(entry.data.get('id', '')) == character_id
            and (not pack_id or entry.pack_id == pack_id)
        ]
        if candidates:
            latest = max(
                candidates,
                key=lambda entry: tuple(
                    int(part)
                    for part in entry.version.lstrip('v').split('.')
                    if part.isdigit()
                ),
            )
            return str(latest.data.get('name', character_id))
        return relation_key.replace('_', ' ')

    def _relation_trust_threshold(self, relation_key: str) -> int:
        relation_parts = relation_key.rsplit(':', 2)
        is_qualified_character = (
            len(relation_parts) == 3
            and relation_parts[2].startswith('v')
            and relation_parts[2][1:].isdigit()
        )
        if is_qualified_character:
            content_type = 'characters'
            pack_id, relation_id, _schema_version = relation_parts
            condition_type = 'npc_relation_at_least'
            condition_field = 'character_ref'
        else:
            content_type = 'events'
            pack_id = 'campaign'
            relation_id = relation_key
            condition_type = 'campaign_relation_at_least'
            condition_field = 'relation_id'

        latest_entries = {}
        for entry in self.registry.entries.values():
            if entry.content_type != content_type:
                continue
            if pack_id and entry.pack_id != pack_id:
                continue
            object_id = str(entry.data.get('id', ''))
            current = latest_entries.get(object_id)
            version_key = tuple(
                int(part)
                for part in entry.version.lstrip('v').split('.')
                if part.isdigit()
            )
            current_key = (
                tuple(
                    int(part)
                    for part in current.version.lstrip('v').split('.')
                    if part.isdigit()
                )
                if current
                else ()
            )
            if current is None or version_key > current_key:
                latest_entries[object_id] = entry

        thresholds = []
        for entry in latest_entries.values():
            pending = [entry.data]
            while pending:
                value = pending.pop()
                if isinstance(value, dict):
                    if (
                        value.get('type') == condition_type
                        and str(value.get(condition_field, '')) == relation_id
                    ):
                        try:
                            thresholds.append(int(value.get('value', 50)))
                        except (TypeError, ValueError):
                            pass
                    pending.extend(value.values())
                elif isinstance(value, list):
                    pending.extend(value)
        return min(thresholds, default=60)

    def _profile_relation_lines(self, payload: dict[str, Any]) -> list[str]:
        relations = payload.get('npc_relations', {})
        if not isinstance(relations, dict):
            return []

        qualified_character_ids = {
            relation_key.rsplit(':', 2)[1]
            for relation_key in relations
            if isinstance(relation_key, str)
            and len(relation_key.rsplit(':', 2)) == 3
            and relation_key.rsplit(':', 2)[2].startswith('v')
        }
        entries = []
        for relation_key, value in relations.items():
            if (
                not isinstance(relation_key, str)
                or isinstance(value, bool)
                or not isinstance(value, int)
            ):
                continue
            relation_parts = relation_key.rsplit(':', 2)
            is_qualified = (
                len(relation_parts) == 3
                and relation_parts[2].startswith('v')
                and relation_parts[2][1:].isdigit()
            )
            if not is_qualified and relation_key in qualified_character_ids:
                continue
            trust_threshold = self._relation_trust_threshold(relation_key)
            stage = (
                '信任'
                if value >= trust_threshold
                else '戒备'
                if value < 50
                else '观望'
            )
            entries.append(
                (self._relation_name(relation_key), stage, value, trust_threshold)
            )

        return [
            f'- {name}：{stage}（{value}/100；信任门槛 {trust_threshold}）'
            for name, stage, value, trust_threshold in sorted(
                entries, key=lambda item: item[0]
            )
        ]

    def status(self, identity: Identity, _argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。发送 `/鬼域 开始` 开始招募。')
        payload = profile['payload']
        owned_count = len(payload.get('owned_ghost_ids', []))
        run = self.repository.get_active_run(identity)
        active_ghost_ids = payload.get('active_ghost_ids')
        if isinstance(active_ghost_ids, (list, tuple)):
            ghost_count = len(active_ghost_ids)
        else:
            ghost_count = 1 if owned_count else 0
        all_deadlocked = False
        if run:
            player_state = run.get('state', {}).get('players', {}).get(profile['profile_id'], {})
            unit_ids = set(player_state.get('ghost_unit_ids', []))
            active_units = [
                unit
                for unit in run.get('state', {}).get('ghost_units', [])
                if unit.get('unit_id') in unit_ids and unit.get('side') == 'friendly'
                and not unit.get('rebelled')
            ]
            ghost_count = len(active_units)
            all_deadlocked = bool(active_units) and all(unit.get('deadlocked') for unit in active_units)
        started = float(payload.get('lifespan_started_at', profile.get('created_at', time.time())))
        total = int(payload.get('lifespan_days', 90))
        elapsed_real_days = int(max(0.0, time.time() - started) // 86400)
        passed_days = max(0, int(payload.get('passed_days', 0) or 0))
        remaining_life = max(0, total - elapsed_real_days - passed_days)
        clock_status = daily_status_line(payload, ghost_count, all_deadlocked)
        clock_status += f'\n剩余寿命：{lifespan_label(remaining_life)}（{remaining_life} 天）'
        if run:
            if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
                return GameResponse(f'你在其他群有进行中的副本：群号 {run['group_id']}。请回原群继续。')
            response = self._run_status(identity, run)
            return GameResponse(f'{response.text}\n{clock_status}', response.buttons)
        return GameResponse(
            f'总部个人档案\n永久驭鬼：{owned_count} 只\n已发现规律：{len(payload.get('discovered_rules', []))} 条\n当前没有进行中的副本。\n{clock_status}'
        )

    def rest(self, identity: Identity, _argument: str='') -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run:
            return GameResponse('休息过日只能在进行中的副本里使用。')
        confirmation = _argument.strip().casefold()
        if confirmation not in {'', '确认', 'confirm'}:
            return GameResponse('格式：`/鬼域 休息` 查看过日代价；确认后发送 `/鬼域 休息 确认`。')
        service = self.party_runs if run['kind'] == 'party' else self.solo_runs
        if confirmation:
            return service.perform_text_action(identity, {'type': 'rest'})
        return service.rest_confirmation(identity)

    def forward(self, identity: Identity, _argument: str='') -> GameResponse:
        return self._adventure_action(identity, {'type': 'forward'})

    def backtrack(self, identity: Identity, _argument: str='') -> GameResponse:
        return self._adventure_action(identity, {'type': 'backtrack'})

    def investigate(self, identity: Identity, _argument: str='') -> GameResponse:
        argument = _argument.strip()
        parts = argument.split(maxsplit=1)
        if not argument or argument == '查看':
            run = self.repository.get_active_run(identity)
            if not run or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
                return GameResponse('当前没有进行中的副本。')
            service = self.party_runs if run['kind'] == 'party' else self.solo_runs
            return service.investigation_response(identity)
        if parts == ['线索']:
            return self._adventure_action(identity, {'type': 'investigate'})
        if len(parts) == 2 and parts[0] == '方式':
            run = self.repository.get_active_run(identity)
            profile = self.repository.get_profile(identity)
            if not run or not profile or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
                return GameResponse('当前没有进行中的副本。')
            profile_id = run['leader_profile_id'] if run['kind'] == 'solo' else profile['profile_id']
            route = run['state'].get('route', {})
            node_ids = route.get('node_ids', [])
            node_index = int(route.get('node_index', -1))
            if not 0 <= node_index < len(node_ids):
                return GameResponse('当前地点无法调查。')
            stories = [entry.data for entry in self.registry.list_entries('stories', run['pack_id'], run['pack_version'])]
            _text, choices = investigation_view(stories, run['state'], profile_id, str(node_ids[node_index]))
            matches = [choice for choice in choices if str(choice.get('label', '')).casefold() == parts[1].casefold()]
            if not matches:
                matches = [
                    {
                        'scene_id': str(scene.get('id', '')),
                        'id': str(approach.get('id', '')),
                    }
                    for story in stories
                    for scene in story.get('investigation_scenes', [])
                    if str(scene.get('location_ref', '')) == str(node_ids[node_index])
                    for approach in scene.get('approaches', [])
                    if str(approach.get('label', '')).casefold() == parts[1].casefold()
                ]
            if len(matches) != 1:
                return GameResponse('没有唯一匹配的调查方式，请发送 `/鬼域 调查` 查看当前可选项目。')
            choice = matches[0]
            return self._adventure_action(identity, {'type': 'investigate_approach', 'scene_id': choice['scene_id'], 'approach_id': choice['id']})
        if len(parts) == 2:
            return self._adventure_action(identity, {
                'type': 'investigate_approach',
                'scene_id': parts[0],
                'approach_id': parts[1],
            })
        return GameResponse('格式：`/鬼域 调查` 查看当前选项，`/鬼域 调查 方式 <中文方式名>` 执行调查，`/鬼域 调查 线索` 收集地点线索。')

    def daily_event(self, identity: Identity, argument: str='') -> GameResponse:
        run = self.repository.get_active_run(identity)
        profile = self.repository.get_profile(identity)
        if not run or not profile or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse('查看和处理总部简报需要先建立档案并进入单人或团队副本。')
        if run['status'] != 'active' or run['state'].get('phase') not in {'explore', 'extraction'}:
            return GameResponse('总部简报只能在副本探索阶段处理，战斗期间不可操作。')
        player_id = run['leader_profile_id'] if run['kind'] == 'solo' else profile['profile_id']
        player_state = run['state'].get('players', {}).get(player_id, {})
        if not player_state.get('alive', int(player_state.get('hp', 0)) > 0) or int(
            player_state.get('hp', 0)
        ) <= 0:
            return GameResponse('你已倒下，无法查看或处理总部简报。')
        if argument.strip().casefold() in {'跳过', 'skip'}:
            return self._adventure_action(identity, {'type': 'daily_event_skip'})
        if argument.strip() and argument.strip() != '查看':
            initialize_daily(profile['payload'])
            event = ensure_daily_event(profile['payload'], self.registry, player_id)
            if event:
                _event_text, choices = event_choice_view(profile['payload'], event)
                matches = [choice for choice in choices if str(choice.get('label', '')).casefold() == argument.strip().casefold() or str(choice.get('id', '')).casefold() == argument.strip().casefold()]
                if len(matches) == 1:
                    return self._adventure_action(identity, {
                        'type': 'daily_event_choice',
                        'choice_id': str(matches[0]['id']),
                    })
            return self._adventure_action(identity, {
                'type': 'daily_event_choice',
                'choice_id': argument.strip(),
            })

        with self.repository.transaction() as connection:
            current = self.repository.profile_in(connection, identity)
            if not current:
                return GameResponse('个人档案不存在。')
            profile_payload = dict(current['payload'])
            initialize_daily(profile_payload)
            event = ensure_daily_event(profile_payload, self.registry, current['profile_id'])
            self.repository.save_profile_payload_in(connection, current['profile_id'], profile_payload)
            if not event:
                return GameResponse('总部当前没有可用简报。')

        text, choices = event_choice_view(profile_payload, event)
        player = run['state'].get('players', {}).get(player_id, {})
        unit_ids = set(player.get('ghost_unit_ids', []))
        owned_units = [
            unit for unit in run['state'].get('ghost_units', [])
            if unit.get('unit_id') in unit_ids and unit.get('side') == 'friendly'
            and not unit.get('rebelled')
        ]
        all_deadlocked = bool(owned_units) and all(unit.get('deadlocked') for unit in owned_units)
        left = daily_remaining(profile_payload, len(owned_units), all_deadlocked)
        text += f"\n{daily_status_line(profile_payload, len(owned_units), all_deadlocked)}"
        service = self.party_runs if run['kind'] == 'party' else self.solo_runs
        event_buttons = tuple(
            service._action_button(
                identity, run,
                {
                    'type': 'daily_event_choice',
                    'choice_id': str(choice['id']),
                    'choice_label': str(choice['label']),
                },
                str(choice['label']),
            )
            for choice in [
                choice for choice in choices if int(choice.get('cost', 1)) <= left
            ][:4]
        )
        skip_button = None
        if not profile_payload.get('daily_event_state', {}).get('resolved'):
            skip_button = service._action_button(
                identity, run, {'type': 'daily_event_skip'}, '跳过简报'
            )
        if choices and not event_buttons:
            text += '\n今日行动已用尽。你可以发送 `/鬼域 休息` 过日，或跳过简报且不消耗行动。'
        buttons = (*event_buttons, *((skip_button,) if skip_button else ()))
        return GameResponse(text, buttons)

    def cases(self, _identity: Identity, argument: str='') -> GameResponse:
        profile = self.repository.get_profile(_identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始` 接受招募。')
        history = profile['payload'].get('case_history', [])
        if not history:
            return GameResponse('案件簿暂时为空。完成或结束一次副本后，关键经历会记入这里。')
        if argument.strip():
            try:
                index = int(argument.strip()) - 1
            except ValueError:
                return GameResponse('格式：`/鬼域 案件` 查看最近记录，或 `/鬼域 案件 <编号>` 查看详情。')
            if index < 0 or index >= len(history):
                return GameResponse('没有找到该编号的案件。发送 `/鬼域 案件` 查看现有记录。')
            case = history[-1 - index]
            outcome = {'completed': '成功撤离', 'retreated': '撤退', 'defeat': '失利', 'abandoned': '放弃'}.get(case.get('outcome'), str(case.get('outcome', '已结束')))
            lines = [
                f"案件记录｜{case.get('domain_name', case.get('domain_id', '未知副本'))}",
                f"游戏日：{case.get('game_date', '未知')}",
                f"结果：{outcome} · 难度：{case.get('difficulty', 'normal')}",
                f"行动：{case.get('actions_taken', 0)} 次 · 休息：{case.get('days_rested', 0)} 天",
                f"发现规律：{len(case.get('discovered_rules', []))} 条",
            ]
            if case.get('party_members'):
                lines.append('参与队员：' + '、'.join(case['party_members']))
            if case.get('visited_nodes'):
                lines.append('路线：' + ' → '.join(case['visited_nodes']))
            if case.get('completed_objectives'):
                lines.append('完成目标：' + '、'.join(item['description'] for item in case['completed_objectives']))
            ending = case.get('ending')
            if isinstance(ending, dict):
                lines.append(f"主线结局：{ending.get('title', '结局')}")
                if ending.get('text'):
                    lines.append(str(ending['text']))
            epilogue = case.get('epilogue')
            if isinstance(epilogue, dict):
                lines.append(f"可选尾声：{epilogue.get('title', '尾声')}")
                if epilogue.get('text'):
                    lines.append(str(epilogue['text']))
            investigation_records = case.get('investigation_choice_records', [])
            if investigation_records:
                lines.append(
                    '调查方式：' + '、'.join(
                        f"{item.get('scene_title', item.get('scene_id', '现场'))}：{item.get('approach_label', item.get('approach_id', '调查'))}"
                        for item in investigation_records
                    )
                )
            elif case.get('investigation_choices'):
                lines.append('调查方式：' + '、'.join(case['investigation_choices']))
            dialogue_records = case.get('dialogue_choice_records', [])
            if dialogue_records:
                lines.append(
                    '重要选择：' + '、'.join(
                        f"{item.get('character_name', item.get('character_id', '人物'))}：{item.get('choice_label', item.get('choice_id', '选择'))}"
                        for item in dialogue_records
                    )
                )
            elif case.get('dialogue_choices'):
                lines.append('重要选择：' + '、'.join(case['dialogue_choices'].values()))
            if case.get('key_clues'):
                lines.extend(f"线索：{clue}" for clue in case['key_clues'][:5])
            if case.get('countered_rules'):
                countered_names = [
                    rule_descriptions.get(str(rule_id), str(rule_id))
                    for rule_id in case['countered_rules']
                ]
                lines.append('成功反制规律：' + '、'.join(countered_names))
            if case.get('npc_relation_changes'):
                applied_relations = [item for item in case['npc_relation_changes'] if item.get('applied')]
                if applied_relations:
                    relations = '、'.join(
                        (
                            f"{self._relation_name(str(item.get('relation_id') or item.get('character_id', '人物')))} "
                            f"{int(item.get('amount', 0)):+d}"
                            + (
                                f"（{int(item['value_before'])}→{int(item['value_after'])}）"
                                if isinstance(item.get('value_before'), int)
                                and isinstance(item.get('value_after'), int)
                                else ''
                            )
                        )
                        for item in applied_relations
                    )
                    lines.append('实际关系变化：' + relations)
                else:
                    lines.append('关系选择已记入本局记录，未计入长期关系档案。')
            return GameResponse('\n'.join(lines))
        main_domains = sorted(
            (
                domain
                for domain in self._latest_domains()
                if not domain.get('unlock', {}).get('optional')
            ),
            key=lambda domain: int(domain.get('chapter', 999)),
        )
        completed_domains = {
            str(domain_id) for domain_id in profile['payload'].get('completed_domains', [])
        }
        completed_main = sum(
            str(domain.get('id', '')) in completed_domains
            for domain in main_domains
        )
        next_main = next(
            (
                domain
                for domain in main_domains
                if str(domain.get('id', '')) not in completed_domains
                and domain_available(profile['payload'], domain)
            ),
            None,
        )
        next_name = (
            str(next_main.get('name', next_main.get('id', '未知章节')))
            if next_main
            else '主线已完成'
        )
        lines = [
            '案件簿｜最近记录',
            f'主线进度：{completed_main}/{len(main_domains)}｜下一章：{next_name}',
        ]
        for index, case in enumerate(reversed(history[-10:]), start=1):
            result = '撤离' if case.get('outcome') == 'completed' else str(case.get('outcome', '结束'))
            lines.append(f"{index}. {case.get('domain_name', case.get('domain_id', '未知副本'))} · {case.get('difficulty', 'normal')} · {result} · 休息 {case.get('days_rested', 0)} 天")
        lines.append('发送 `/鬼域 案件 <编号>` 查看记录详情。')
        return GameResponse('\n'.join(lines))

    def clue_book(self, identity: Identity, _argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始` 接受招募。')
        payload = profile['payload']
        lines = ['线索簿｜已确认信息']
        rule_descriptions = {}
        for entry in self.registry.entries.values():
            if entry.content_type != 'ghosts':
                continue
            for rule in entry.data.get('rules', []):
                rule_id = str(rule.get('id', ''))
                if rule_id:
                    rule_descriptions.setdefault(
                        rule_id,
                        f"{entry.data.get('name', entry.data.get('id', rule_id))}：{rule.get('description', rule_id)}",
                    )
        for rule_id in sorted(set(str(item) for item in payload.get('discovered_rules', []))):
            description = rule_descriptions.get(rule_id, rule_id)
            lines.append(f"- 规律：{description}")
        for clue in payload.get('legacy_clues', []):
            lines.append(f"- 七老遗留线索：{clue}")
        history = payload.get('case_history', [])
        for case in reversed(history[-10:]):
            case_rules = case.get('discovered_rules', [])
            case_countered_rules = case.get('countered_rules', [])
            case_clues = case.get('key_clues', [])
            story_flags = case.get('story_flags', {})
            if not case_rules and not case_countered_rules and not case_clues and not story_flags:
                continue
            case_name = case.get('domain_name', case.get('domain_id', '副本'))
            case_date = case.get('game_date')
            suffix = f" · {case_date}" if case_date else ''
            lines.append(f"{case_name}{suffix}：")
            for rule_id in case_rules:
                description = rule_descriptions.get(str(rule_id), str(rule_id))
                lines.append(f"  - 规律：{description}")
            for rule_id in case_countered_rules:
                description = rule_descriptions.get(str(rule_id), str(rule_id))
                lines.append(f"  - 已成功反制：{description}")
            for clue in case_clues:
                lines.append(f"  - 线索：{clue}")
            for flag in story_flags:
                lines.append(f"  - 重要标记：{flag}")
        if len(lines) == 1:
            return GameResponse('线索簿暂时为空。完成副本调查并发现规律后，已确认信息会记录在这里。')
        return GameResponse('\n'.join(lines))

    def memory_book(self, identity: Identity, argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始` 接受招募。')
        records = [
            record
            for record in profile['payload'].get('campaign_event_log', [])
            if isinstance(record, dict)
        ]
        if not records:
            return GameResponse('总部简报记忆簿暂时为空。处理或跳过总部简报后，个人选择与结果会记录在这里。')

        def render_record(index: int, record: dict[str, Any]) -> list[str]:
            date_text = str(record.get('date', '未知日期'))
            event_name = str(record.get('event_name', record.get('event_id', '总部简报')))
            choice_label = str(record.get('choice_label', '已处理'))
            outcome = '已跳过' if record.get('outcome') == 'skipped' else '已处理'
            receipt = str(record.get('receipt', '')).strip()
            lines = [
                f'{index}. {date_text}｜{event_name}',
                f'选择：{choice_label}（{outcome}）',
            ]
            if receipt:
                lines.append(f'结果：{receipt}')
            return lines

        if argument.strip():
            try:
                index = int(argument.strip())
            except ValueError:
                return GameResponse('格式：`/鬼域 记忆` 查看最近记录，或 `/鬼域 记忆 <编号>` 查看指定记录。')
            if index < 1 or index > len(records):
                return GameResponse(f'没有第 {index} 条简报记忆。当前共保存 {len(records)} 条。')
            record = records[-index]
            lines = ['总部简报记忆簿｜记录详情', *render_record(index, record)]
            return GameResponse('\n'.join(lines))

        visible_records = records[-10:]
        lines = [f'总部简报记忆簿｜最近 {len(visible_records)} 条']
        for index, record in enumerate(reversed(visible_records), start=1):
            lines.extend(render_record(index, record))
        if len(records) > len(visible_records):
            lines.append(f'更早记录可用 `/鬼域 记忆 {len(visible_records) + 1}` 查看。')
        return GameResponse('\n'.join(lines))

    def talk(self, identity: Identity, character_name: str='') -> GameResponse:
        if not character_name:
            return GameResponse('格式：`/鬼域 交谈 <人物名>`。')
        run = self.repository.get_active_run(identity)
        if not run or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse('当前群没有你的进行中副本。')
        service = self.party_runs if run['kind'] == 'party' else self.solo_runs
        return service.dialogue_response(identity, character_name)

    def journal(self, identity: Identity, query: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立个人档案。')
        discovered = set(str(rule_id) for rule_id in profile['payload'].get('discovered_rules', []))
        if not discovered:
            return GameResponse('规律图鉴尚为空。')

        needle = query.strip().casefold()
        if needle:
            latest: dict[tuple[str, str], tuple[tuple[int, ...], Any, dict[str, Any]]] = {}
            for entry in self.registry.entries.values():
                if entry.content_type != 'ghosts':
                    continue
                ghost_id = str(entry.data.get('id', ''))
                ghost_name = str(entry.data.get('name', ghost_id))
                ghost_matches = needle in {ghost_id.casefold(), ghost_name.casefold()}
                for rule in entry.data.get('rules', []):
                    rule_id = str(rule.get('id', ''))
                    if rule_id not in discovered or not (ghost_matches or needle == rule_id.casefold()):
                        continue
                    key = (ghost_id, rule_id)
                    version_key = tuple(int(part) for part in entry.version.lstrip('v').split('.') if part.isdigit()) or (0,)
                    current = latest.get(key)
                    if current is None or version_key > current[0]:
                        latest[key] = (version_key, entry, rule)
            if not latest:
                return GameResponse('没有找到与该名称匹配的已发现规律。请发送 `/鬼域 图鉴` 查看已掌握条目。')
            lines = [f'📖 图鉴详情｜{query.strip()}']
            for _version, entry, rule in latest.values():
                lines.append(f'【{entry.data.get("name", entry.data.get("id", "驭鬼"))}】{rule.get("description", rule.get("id", "规律"))}')
                lines.extend(f'线索：{clue}' for clue in rule.get('clues', []))
                counter_method = str(rule.get('counter_method', '')).strip()
                if counter_method:
                    lines.append(f'反制：{counter_method}')
            return GameResponse('\n'.join(lines))

        names = []
        for rule_id in sorted(discovered):
            name = rule_id
            for entry in self.registry.entries.values():
                if entry.content_type != 'ghosts':
                    continue
                rule = next((item for item in entry.data.get('rules', []) if item.get('id') == rule_id), None)
                if not rule:
                    continue
                name = f'{entry.data["name"]}：{rule.get("description", rule_id)}'
                break
            names.append(f'- {name}')
        return GameResponse('永久规律图鉴：\n' + '\n'.join(names) + '\n发送 `/鬼域 图鉴 <驭鬼名或规律ID>` 查看线索与反制详情。')

    def choose(self, identity: Identity, argument: str='') -> GameResponse:
        parts = argument.split(maxsplit=1)
        if len(parts) != 2:
            return GameResponse('格式：`/鬼域 选择 <人物名> <中文选项>`。也可以使用交谈按钮。')
        run = self.repository.get_active_run(identity)
        if run and run['adapter_id'] == identity.adapter_id and run['group_id'] == identity.group_id:
            character = self.registry.find_entry('characters', parts[0], run['pack_id'], run['pack_version'])
            if character:
                character_id = str(character.data.get('id', parts[0]))
            else:
                character_id = parts[0]
        else:
            character_id = parts[0]
        return self._adventure_action(identity, {'type': 'story_choice', 'character_id': character_id, 'choice_id': parts[1]})

    def observe(self, identity: Identity, target: str='') -> GameResponse:
        return self._battle_action(identity, {'type': 'observe', 'target': target})

    def command_ghost(self, identity: Identity, argument: str='') -> GameResponse:
        parts = argument.split(maxsplit=3)
        if len(parts) < 2:
            return GameResponse('格式：`/鬼域 指挥 <槽位> <攻击|技能|护主|护送后撤|跳过> [目标或技能名]`。')
        try:
            slot = int(parts[0])
        except ValueError:
            return GameResponse('驭鬼槽位请填写数字，例如 `/鬼域 指挥 1 攻击 敲门鬼`。')
        verb = parts[1]
        rest = parts[2:] if len(parts) > 2 else []
        action = {'slot': slot}
        if verb in {'attack', '攻击'}:
            action.update(type='attack', target=' '.join(rest))
        elif verb in {'skill', '技能'}:
            action.update(type='skill', skill_id=rest[0] if rest else '')
            if len(rest) > 1:
                action['target'] = ' '.join(rest[1:])
        elif verb in {'guard', '护主'}:
            action['type'] = 'guard'
        elif verb in {'escort', '后撤', '护送后撤'}:
            action['type'] = 'escort_retreat'
        elif verb in {'skip', '跳过', '防守'}:
            action['type'] = 'skip'
        else:
            return GameResponse('未知驭鬼指令；可用：攻击、技能、护主、护送后撤、跳过。')
        return self._battle_action(identity, action)

    def use_item(self, identity: Identity, argument: str='') -> GameResponse:
        parts = argument.split(maxsplit=1)
        if not parts:
            return GameResponse('格式：`/鬼域 使用 <道具名> [玩家|鬼名]`。')
        action = {'type': 'item', 'item_id': parts[0]}
        if len(parts) > 1:
            action['target'] = parts[1]
        return self._battle_action(identity, action)

    def capture(self, identity: Identity, argument: str='') -> GameResponse:
        parts = argument.split(maxsplit=1)
        if not parts:
            return GameResponse('格式：`/鬼域 捕获 <鬼名> [坟土|棺材钉]`。')
        action = {'type': 'capture', 'target': parts[0]}
        if len(parts) > 1:
            action['item_id'] = parts[1]
        return self._battle_action(identity, action)

    def deadlock(self, identity: Identity, target: str='') -> GameResponse:
        if not target:
            threshold = DEFAULT_CONFIG.deadlock_threshold
            return GameResponse(
                f'格式：死机命令需要驭鬼复苏至少 {threshold}% 且存在冲突对象。'
            )
        return self._adventure_action(identity, {'type': 'deadlock', 'target': target})

    def guard(self, identity: Identity, _argument: str='') -> GameResponse:
        return self._battle_action(identity, {'type': 'guard'})

    def skip(self, identity: Identity, _argument: str='') -> GameResponse:
        return self._battle_action(identity, {'type': 'skip'})

    def retreat(self, identity: Identity, _argument: str='') -> GameResponse:
        return self._adventure_action(identity, {'type': 'retreat'})

    def extract(self, identity: Identity, _argument: str='') -> GameResponse:
        return self._adventure_action(identity, {'type': 'extract'})

    def inventory(self, identity: Identity, _argument: str='') -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run or run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse('当前群没有你的进行中副本。')
        profile = self.repository.get_profile(identity)
        player = run['state'].get('players', {}).get(profile['profile_id'], {}) if profile else {}
        inventory = player.get('inventory', {})
        if not inventory:
            return GameResponse('本局背包为空。')
        lines = []
        for item_id, count in inventory.items():
            entry = self.registry.get('items', item_id, run['pack_id'], run['pack_version'])
            lines.append(f'{entry.data['name'] if entry else item_id} ×{count}')
        return GameResponse('本局背包：\n' + '\n'.join(lines))

    def formation(self, identity: Identity, argument: str='') -> GameResponse:
        profile = self.repository.get_profile(identity)
        if not profile:
            return GameResponse('尚未建立总部档案。先发送 `/鬼域 开始` 招募初始驭鬼。')
        run = self.repository.get_active_run(identity)
        if run and run['adapter_id'] == identity.adapter_id and run['group_id'] == identity.group_id:
            return GameResponse('副本进行中不能修改编队；结束本局后可调整下一局出战驭鬼。')

        profile_payload = profile['payload']
        owned_ids = [str(ghost_id) for ghost_id in profile_payload.get('owned_ghost_ids', [])]
        if not owned_ids:
            return GameResponse('档案中还没有可编入队伍的驭鬼。')
        fallback_pack = str(profile_payload.get('starter_pack_id', ''))
        fallback_version = str(profile_payload.get('starter_pack_version', ''))
        starter_id = str(profile_payload.get('starter_ghost_id', owned_ids[0]))
        active = profile_payload.get('active_ghost_ids')
        if not isinstance(active, list) or not active:
            active = [starter_id if starter_id in owned_ids else owned_ids[0]]
        active = [str(ghost_id) for ghost_id in active]
        max_slots = max(1, min(6, int(profile_payload.get('max_ghost_slots', 2))))

        parts = argument.split(maxsplit=1)
        if parts:
            operation = parts[0]
            needle = parts[1].strip().casefold() if len(parts) > 1 else ''
            if operation not in {'加入', '移除'} or not needle:
                return GameResponse('格式：`/鬼域 编队 加入 <驭鬼ID>` 或 `/鬼域 编队 移除 <驭鬼ID>`。')
            selected_entry = None
            for ghost_id in owned_ids:
                entry = resolve_owned_ghost_entry(self.registry, profile_payload, ghost_id, fallback_pack, fallback_version)
                if entry and (ghost_id.casefold() == needle or str(entry.data.get('name', '')).casefold() == needle):
                    selected_entry = entry
                    break
            if selected_entry is None:
                return GameResponse('只能编入档案中已有的驭鬼；发送 `/鬼域 编队` 查看可用名单。')
            ghost_id = str(selected_entry.data['id'])
            with self.repository.transaction() as connection:
                if self.repository.active_run_in(connection, identity):
                    return GameResponse('副本进行中不能修改编队；结束本局后再调整。')
                current = self.repository.profile_in(connection, identity)
                if not current:
                    return GameResponse('个人档案不存在。')
                payload = dict(current['payload'])
                current_owned = [str(item) for item in payload.get('owned_ghost_ids', [])]
                if ghost_id not in current_owned:
                    return GameResponse('该驭鬼已不在你的档案中；请重新查看编队。')
                if (
                    operation == '加入'
                    and ghost_id not in stored_deadlocked_ghost_ids(payload)
                    and stored_ghost_recovery(payload, ghost_id)
                    >= DEFAULT_CONFIG.collapse_threshold
                ):
                    return GameResponse('该驭鬼已因复苏失控无法重新出战；发送 `/鬼域 开始 恢复` 招募替代驭鬼。')
                roster = payload.get('active_ghost_ids')
                if not isinstance(roster, list) or not roster:
                    current_starter = str(payload.get('starter_ghost_id', current_owned[0]))
                    roster = [current_starter if current_starter in current_owned else current_owned[0]]
                roster = [str(item) for item in roster]
                slots = max(1, min(6, int(payload.get('max_ghost_slots', 2))))
                if operation == '加入':
                    if ghost_id in roster:
                        return GameResponse(f'【{selected_entry.data["name"]}】已在当前编队中。')
                    if len(roster) >= slots:
                        return GameResponse(f'编队槽位已满（{len(roster)}/{slots}）；先提升槽位或移除一只驭鬼。')
                    roster.append(ghost_id)
                else:
                    if ghost_id not in roster:
                        return GameResponse(f'【{selected_entry.data["name"]}】不在当前编队中。')
                    if len(roster) <= 1:
                        return GameResponse('至少保留一只出战驭鬼。')
                    roster.remove(ghost_id)
                payload['active_ghost_ids'] = roster
                refs = payload.get('owned_ghost_refs')
                if not isinstance(refs, dict):
                    refs = {}
                refs[ghost_id] = {'pack_id': selected_entry.pack_id, 'pack_version': selected_entry.version}
                payload['owned_ghost_refs'] = refs
                self.repository.save_profile_payload_in(connection, current['profile_id'], payload)
            update = f'编队已更新：{operation}【{selected_entry.data["name"]}】。当前 {len(roster)}/{slots} 个槽位。'
            view = self.formation(identity)
            return GameResponse(update + '\n' + view.text, view.buttons)

        names = []
        buttons = []
        for ghost_id in owned_ids:
            entry = resolve_owned_ghost_entry(self.registry, profile_payload, ghost_id, fallback_pack, fallback_version)
            name = str(entry.data.get('name', ghost_id)) if entry else ghost_id
            names.append(f'{"✅" if ghost_id in active else "▫️"} {name}')
            if entry and self._supports_callback_buttons(identity):
                operation = '移除' if ghost_id in active else '加入'
                label = f'{"撤下" if operation == "移除" else "上阵"}·{name}'[:16]
                buttons.append(ButtonSpec(label, f'prompt:formation:{operation}:{ghost_id}', input_command=f'/鬼域 编队 {operation} {name}'))
        text = f'🧩 出战编队（槽位 {len(active)}/{max_slots}）\n' + '\n'.join(names)
        if not self._supports_callback_buttons(identity):
            text += '\n可发送 `/鬼域 编队 加入 <鬼ID>` 或 `/鬼域 编队 移除 <鬼ID>` 调整。'
        return GameResponse(text, tuple(buttons[:5]))

    def _adventure_action(self, identity: Identity, action: dict[str, Any]) -> GameResponse:
        run = self.repository.get_active_run(identity)
        if run and run['kind'] == 'party':
            return self.party_runs.perform_text_action(identity, action)
        return self.solo_runs.perform_text_action(identity, action)

    def _battle_action(self, identity: Identity, action: dict[str, Any]) -> GameResponse:
        return self._adventure_action(identity, action)

    def join(self, identity: Identity, invite_code: str='') -> GameResponse:
        return GameResponse(self.party_runs.join(identity, invite_code).message)

    def select_ghost(self, identity: Identity, ghost_name: str='') -> GameResponse:
        if not ghost_name:
            return GameResponse('格式：`/鬼域 出战 <个人档案中已拥有的鬼名>`。')
        result = self.party_runs.select_ghost(identity, ghost_name)
        return GameResponse(result.message)

    def ready(self, identity: Identity, _argument: str='') -> GameResponse:
        return GameResponse(self.party_runs.ready(identity).message)

    def start_party(self, identity: Identity, _argument: str='') -> GameResponse:
        result = self.party_runs.start(identity)
        if result.ok:
            return self.party_runs.response_after_action(identity, result.message)
        return GameResponse(result.message)

    def leave(self, identity: Identity, _argument: str='') -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run:
            return GameResponse('你当前没有进行中的副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群操作：群号 {run['group_id']}。')
        if run['kind'] == 'solo':
            return GameResponse('单人副本请使用 `/鬼域 撤退` 或 `/鬼域 放弃`。')
        if run['status'] != 'lobby':
            return GameResponse('团队副本开始后不能离队。')
        profile = self.repository.get_profile(identity)
        if profile and profile['profile_id'] == run['leader_profile_id']:
            return GameResponse('队长不能单独离队；如需结束大厅，请使用 `/鬼域 放弃`。')
        return GameResponse('确认离开待组队大厅？', (self.party_runs.confirmation_button(identity, run),))

    def abandon(self, identity: Identity, argument: str='') -> GameResponse:
        run = self.repository.get_active_run(identity)
        if not run:
            return GameResponse('你当前没有进行中的副本。')
        if run['adapter_id'] != identity.adapter_id or run['group_id'] != identity.group_id:
            return GameResponse(f'请回副本发起群操作：群号 {run['group_id']}。')
        confirmation = argument.split(maxsplit=1)
        if confirmation:
            if len(confirmation) != 2 or confirmation[0] not in {'确认', 'confirm'} or confirmation[1].upper() != run['invite_code'].upper():
                return GameResponse(f'确认格式：`/鬼域 放弃 确认 {run['invite_code']}`。请核对当前副本邀请码后再发送。')
            if run['kind'] == 'solo':
                action = self.solo_runs.abandon_button(identity, run)
                result = self.solo_runs.confirm_abandon(identity, action.action_id)
            else:
                if run['status'] != 'lobby':
                    return GameResponse('团队副本开始后不能解散放弃。')
                profile = self.repository.get_profile(identity)
                if not profile or profile['profile_id'] != run['leader_profile_id']:
                    return GameResponse('只有团队队长可以解散并放弃该副本。')
                action = self.party_runs.confirmation_button(identity, run)
                result = self.party_runs.confirm_abandon(identity, action.action_id)
            return GameResponse(result.message)
        if run['kind'] == 'solo':
            button = self.solo_runs.abandon_button(identity, run)
        else:
            if run['status'] != 'lobby':
                return GameResponse('团队副本开始后不能解散放弃。')
            profile = self.repository.get_profile(identity)
            if not profile or profile['profile_id'] != run['leader_profile_id']:
                return GameResponse('只有队长可以解散团队大厅；如需离开，请使用 `/鬼域 离队`。')
            button = self.party_runs.confirmation_button(identity, run)
        message = f'放弃副本会结束当前 Run；个人档案不会删除。发送 `/鬼域 放弃 确认 {run['invite_code']}` 完成确认。'
        return GameResponse(message, (button,))

    def _run_status(self, identity: Identity, run: dict[str, Any]) -> GameResponse:
        if run['kind'] == 'solo':
            state = run['state']
            if state.get('phase') == 'battle':
                text = '已恢复战斗。' + self.solo_runs._battle_status_text(run)
                return self.solo_runs.response_after_action(identity, text)
            route = state.get('route', {})
            domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
            nodes = domain.data.get('nodes', []) if domain else []
            domain_name = domain.data.get('name', run['domain_id']) if domain else run['domain_id']
            index = int(route.get('node_index', 0))
            location = nodes[index].get('name', '未知地点') if 0 <= index < len(nodes) else '未知地点'
            if state.get('phase') == 'extraction':
                return self.solo_runs.response_after_action(identity, f'你已到达【{location}】，可以安全撤离。')
            return GameResponse(f'{domain_name}单人副本（{run['invite_code']}）\n地点：{location}\n发送 `/鬼域 前进` 继续调查，或发送 `/鬼域 背包` 查看补给。')
        if run['status'] == 'active':
            return self.party_runs.status_response(identity)
        state_label = '待组队'
        names = '、'.join((member['user_id'] for member in run['members']))
        domain = self.registry.get('domains', run['domain_id'], run['pack_id'], run['pack_version'])
        domain_name = domain.data.get('name', run['domain_id']) if domain else run['domain_id']
        minimum = 2
        missing_members = max(0, minimum - int(run['member_count']))
        next_step = (
            f'还需 {missing_members} 名队员，发送 `/鬼域 加入 {run["invite_code"]}`。'
            if missing_members
            else '全员准备后由队长发送 `/鬼域 开始任务`。'
        )
        return GameResponse(
            f'{domain_name}团队副本（{state_label}）\n邀请码：{run["invite_code"]}\n'
            f'队员（{run["member_count"]}/4，至少2名）：{names}\n'
            f'准备：{run["ready_count"]}/{run["member_count"]}\n{next_step}'
        )


