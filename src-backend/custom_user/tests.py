import datetime
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from competition.models import ActivityGoal, Competition
from custom_user.models import CustomUser
from custom_user.point_recalc import Scorer, recalc_points
from workouts.models import Workout


class RecalcPointsTest(TestCase):
    """ points_capped after workouts were added or changed one after the other """

    def setUp(self):
        for task in ('custom_user.point_recalc.recalc_points', 'custom_user.models.welcome_email'):
            patcher = mock.patch(f'{task}.apply_async')
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)

        self.user = CustomUser.objects.create(email='user@example.com', first_name='Test', last_name='User')
        self.competition = Competition.objects.create(
            owner=self.user,
            name='Test',
            start_date=datetime.date(2026, 6, 1),
            end_date=datetime.date(2026, 6, 30),
        )
        self.competition.activitygoal_set.all().delete()

    def add_goal(self, **kwargs):
        # 1 minute is 1 point
        return ActivityGoal.objects.create(competition=self.competition, name='Exercise', metric='min', goal=100, **kwargs)

    def add_workout(self, day, hour, minutes):
        workout = Workout.objects.create(
            user=self.user,
            sport_type='Run',
            start_datetime=datetime.datetime(2026, 6, day, hour, tzinfo=datetime.timezone.utc),
            duration=datetime.timedelta(minutes=minutes),
            intensity_category=2,
        )
        recalc_points()
        return workout

    def points(self, goal):
        points = goal.points_set.order_by('workout__start_datetime').values_list('points_capped', flat=True)
        return [round(float(i)) for i in points]

    def test_max_per_day(self):
        goal = self.add_goal(max_per_day=60)
        self.add_workout(day=2, hour=8, minutes=45)
        self.add_workout(day=2, hour=18, minutes=45)
        self.add_workout(day=3, hour=8, minutes=45)
        self.assertEqual(self.points(goal), [45, 15, 45])

    def test_min_per_day(self):
        goal = self.add_goal(min_per_day=60)
        self.add_workout(day=2, hour=8, minutes=45)
        self.add_workout(day=2, hour=18, minutes=45)
        self.assertEqual(self.points(goal), [0, 30])

    def test_max_per_week(self):
        goal = self.add_goal(max_per_week=100)
        # 1 June 2026 is a Monday
        self.add_workout(day=1, hour=8, minutes=60)
        self.add_workout(day=7, hour=18, minutes=60)
        self.add_workout(day=8, hour=8, minutes=60)
        self.assertEqual(self.points(goal), [60, 40, 60])

    def test_workout_added_during_a_recalc(self):
        goal = self.add_goal(max_per_day=60)
        calculate_points = Scorer.calculate_points

        def add_a_workout_meanwhile(scorer, points):
            if not Workout.objects.filter(start_datetime__hour=18).exists():
                Workout.objects.create(
                    user=self.user,
                    sport_type='Run',
                    start_datetime=datetime.datetime(2026, 6, 2, 18, tzinfo=datetime.timezone.utc),
                    duration=datetime.timedelta(minutes=45),
                    intensity_category=2,
                )
            return calculate_points(scorer, points)

        with mock.patch.object(Scorer, 'calculate_points', autospec=True, side_effect=add_a_workout_meanwhile):
            self.add_workout(day=2, hour=8, minutes=45)
        # the run that follows also caps the workout that was added meanwhile
        recalc_points()
        self.assertEqual(self.points(goal), [45, 15])

    def test_workout_moved_to_an_earlier_day(self):
        goal = self.add_goal(max_per_day=60)
        self.add_workout(day=2, hour=18, minutes=45)
        workout = self.add_workout(day=20, hour=8, minutes=45)
        workout.start_datetime = datetime.datetime(2026, 6, 2, 8, tzinfo=datetime.timezone.utc)
        workout.save()
        recalc_points()
        self.assertEqual(self.points(goal), [45, 15])
