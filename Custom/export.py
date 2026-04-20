"""
Minari data collector for ML-Agents training.

Uses minari.create_dataset_from_buffers() to collect trajectories directly
from the training loop, bypassing Gym wrapper issues with multi-environment.
"""

from typing import Dict, List, Optional, Any, Callable
from dataclasses import dataclass, field
import numpy as np
import atexit

from minari import create_dataset_from_buffers
from minari.data_collector import EpisodeBuffer
import gymnasium as gym

from mlagents.trainers.trajectory import Trajectory
from mlagents_envs.base_env import ActionTuple, ActionSpec
from mlagents_envs.base_env import ObservationSpec


@dataclass
class EpisodeData:
    observations: Dict[str, List[np.ndarray]] = field(default_factory=dict)
    actions: List[np.ndarray] = field(default_factory=list)
    rewards: List[float] = field(default_factory=list)
    terminations: List[bool] = field(default_factory=list)
    truncations: List[bool] = field(default_factory=list)

    def add_obs(self, sensor_names: List[str], obs: List[np.ndarray]) -> None:
        for name, arr in zip(sensor_names, obs):
            if name not in self.observations:
                self.observations[name] = []
            self.observations[name].append(arr.astype(np.float32, copy=False))

    def to_episode_buffer(self) -> EpisodeBuffer:
        return EpisodeBuffer(
            observations={name: np.stack(arrs) for name, arrs in self.observations.items()},
            actions=self.actions,
            rewards=self.rewards,
            terminations=self.terminations,
            truncations=self.truncations,
        )


class DatasetCollector:
    """Collects ML-Agents trajectories and converts them to Minari format."""

    def __init__(self, dataset_id: str, observation_specs: List[ObservationSpec], action_spec: ActionSpec):
        self.dataset_id = dataset_id
        self._sensor_names = [spec.name for spec in observation_specs]
        self._episode_data: Dict[str, EpisodeData] = {}
        self._completed_episodes: List[EpisodeBuffer] = []
        self._total_steps = 0
        self._saved = False

        # Build observation space
        self.observation_space = gym.spaces.Dict({
            spec.name: gym.spaces.Box(low=-np.inf, high=np.inf, shape=spec.shape, dtype=np.float32)
            for spec in observation_specs
        })

        # Build action space and set converter
        if action_spec.continuous_size > 0:
            self.action_space = gym.spaces.Box(low=-1.0, high=1.0, shape=(action_spec.continuous_size,), dtype=np.float32)
            self._get_action: Callable[[ActionTuple], np.ndarray] = lambda a: a.continuous.flatten().astype(np.float32)
        elif action_spec.discrete_branches:
            branches = action_spec.discrete_branches
            self.action_space = gym.spaces.Discrete(n=branches[0]) if len(branches) == 1 else gym.spaces.MultiDiscrete(nvec=list(branches))
            self._get_action = lambda a: a.discrete.flatten().astype(np.int32)
        else:
            self.action_space = None
            self._get_action = lambda a: np.array([], dtype=np.float32)

        print(f"[DatasetCollector] Sensors: {self._sensor_names}")
        print(f"[DatasetCollector] Action space: {self.action_space}")
        atexit.register(self._save_on_exit)

    def add_trajectory(self, trajectory: Trajectory) -> None:
        agent_id = trajectory.agent_id
        if agent_id not in self._episode_data:
            self._episode_data[agent_id] = EpisodeData()

        ep = self._episode_data[agent_id]
        for step in trajectory.steps:
            ep.add_obs(self._sensor_names, step.obs)
            ep.actions.append(self._get_action(step.action))
            ep.rewards.append(float(step.reward))
            ep.terminations.append(step.done and not step.interrupted)
            ep.truncations.append(step.interrupted)
            self._total_steps += 1

        if trajectory.steps and trajectory.steps[-1].done:
            ep.add_obs(self._sensor_names, trajectory.next_obs)
            self._completed_episodes.append(ep.to_episode_buffer())
            del self._episode_data[agent_id]

    def save_dataset(self, **metadata) -> Optional[Any]:
        if self._saved:
            print("[DatasetCollector] Already saved")
            return None

        all_episodes = self._completed_episodes.copy()

        # Handle incomplete episodes
        for agent_id, ep in self._episode_data.items():
            if ep.observations:
                if ep.truncations:
                    ep.truncations[-1] = True
                for arrs in ep.observations.values():
                    arrs.append(arrs[-1])
                all_episodes.append(ep.to_episode_buffer())

        if not all_episodes:
            print("[DatasetCollector] No episodes to save")
            return None

        print(f"[DatasetCollector] Saving {len(all_episodes)} episodes, {self._total_steps} steps...")

        try:
            dataset = create_dataset_from_buffers(
                dataset_id=self.dataset_id,
                buffer=all_episodes,
                observation_space=self.observation_space,
                action_space=self.action_space,
                algorithm_name="mlagents-ppo",
                author="Ocramaru",
                author_email="marcocassar@mdcusa.net",
                code_permalink="https://github.com/Ocramaru/UnityMLPlayground.git",
                description=f"ML-Agents training ({len(all_episodes)} episodes, {self._total_steps} steps)",
                **metadata
            )
            self._saved = True
            print(f"[DatasetCollector] SUCCESS - saved: {self.dataset_id}")
            print(f"[DatasetCollector] Location: {dataset.spec.data_path}")
            return dataset
        except Exception as e:
            print(f"[DatasetCollector] FAILED: {e}")
            raise

    def _save_on_exit(self) -> None:
        if not self._saved and (self._completed_episodes or self._episode_data):
            try:
                self.save_dataset()
            except Exception as e:
                import traceback
                print(f"[DatasetCollector] Save failed: {e}")
                traceback.print_exc()


# Global state
_global_collector: Optional[DatasetCollector] = None
_pending_dataset_id: Optional[str] = None


def get_collector() -> Optional[DatasetCollector]:
    return _global_collector


def set_dataset_id(dataset_id: str) -> None:
    global _pending_dataset_id
    _pending_dataset_id = dataset_id
    print(f"[DatasetCollector] Collection enabled: {dataset_id}")


def init_collector(observation_specs: List[ObservationSpec], action_spec: ActionSpec) -> Optional[DatasetCollector]:
    global _global_collector, _pending_dataset_id
    if _pending_dataset_id is None:
        return None
    _global_collector = DatasetCollector(_pending_dataset_id, observation_specs, action_spec)
    _pending_dataset_id = None
    return _global_collector


def is_collection_enabled() -> bool:
    return _pending_dataset_id is not None or _global_collector is not None
