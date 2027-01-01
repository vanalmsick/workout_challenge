import datetime
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from competition.models import ActivityGoal, Competition
from custom_user.models import CustomUser, RecalcRequest
from workouts.models import Workout


class CountedWorkoutsTest(TestCase):
    """ which workouts have points after the competition or its members changed """

    def setUp(self):
        for task in ('custom_user.point_recalc.recalc_points', 'custom_user.models.welcome_email'):
            patcher = mock.patch(f'{task}.apply_async')
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)

        self.owner = self.add_user('owner@example.com')
        self.competition = Competition.objects.create(
            owner=self.owner,
            name='Test',
            start_date=datetime.date(2026, 6, 10),
            end_date=datetime.date(2026, 6, 20),
        )
        self.competition.activitygoal_set.all().delete()

    def add_user(self, email):
        return CustomUser.objects.create(email=email, first_name='Test', last_name='User')

    def add_goal(self, **kwargs):
        return ActivityGoal.objects.create(competition=self.competition, name='Exercise', metric='min', goal=100, **kwargs)

    def add_workout(self, user, day, hour=12, sport_type='Ride', **kwargs):
        return Workout.objects.create(
            user=user,
            sport_type=sport_type,
            start_datetime=datetime.datetime(2026, 6, day, hour, tzinfo=datetime.timezone.utc),
            duration=datetime.timedelta(minutes=30),
            intensity_category=2,
            **kwargs,
        )

    def counted(self, goal):
        return [
            (i.workout.start_datetime.day, i.workout.sport_type)
            for i in goal.points_set.select_related('workout').order_by('workout__start_datetime')
        ]

    def test_shorter_competition_keeps_the_new_last_day(self):
        goal = self.add_goal()
        for day in (14, 15, 16):
            self.add_workout(self.owner, day)
        self.competition.end_date = datetime.date(2026, 6, 15)
        self.competition.save()
        self.assertEqual(self.counted(goal), [(14, 'Ride'), (15, 'Ride')])

    def test_new_member_without_steps(self):
        goal = self.add_goal(count_steps_as_walks=False)
        goal_with_steps = self.add_goal(count_steps_as_walks=True)
        user = self.add_user('user@example.com')
        self.add_workout(user, 12)
        self.add_workout(user, 13, sport_type='Steps', steps=10_000)
        user.my_competitions.add(self.competition)
        self.assertEqual(self.counted(goal), [(12, 'Ride')])
        self.assertEqual(self.counted(goal_with_steps), [(12, 'Ride'), (13, 'Steps')])

    def raw_points(self, goal):
        return [float(i.points_raw) for i in goal.points_set.order_by('workout__start_datetime')]

    def test_changed_goal_target(self):
        goal = self.add_goal()
        self.add_workout(self.owner, 12)
        self.assertEqual(self.raw_points(goal), [30])
        goal.goal = 50
        goal.save()
        self.assertEqual(self.raw_points(goal), [60])

    def test_changed_goal_metric(self):
        goal = self.add_goal()
        self.add_workout(self.owner, 12)
        goal.metric = 'num'
        goal.goal = 2
        goal.save()
        self.assertEqual(self.raw_points(goal), [50])

    def test_longer_competition_without_steps(self):
        goal = self.add_goal(count_steps_as_walks=False)
        for day in (5, 25):
            self.add_workout(self.owner, day)
            self.add_workout(self.owner, day, sport_type='Steps', steps=10_000)
        self.competition.start_date = datetime.date(2026, 6, 1)
        self.competition.end_date = datetime.date(2026, 6, 30)
        self.competition.save()
        self.assertEqual(self.counted(goal), [(5, 'Ride'), (25, 'Ride')])

    def move(self, workout, day):
        RecalcRequest.objects.all().delete()
        workout.start_datetime = workout.start_datetime.replace(day=day)
        workout.save()

    def recalc_days(self, goal):
        return {i.start_datetime.day for i in RecalcRequest.objects.filter(goal=goal)}

    def test_workout_moved_out_of_the_competition(self):
        goal = self.add_goal()
        workout = self.add_workout(self.owner, 15)
        for day in (5, 25):
            with self.subTest(day=day):
                self.move(workout, 15)
                self.assertEqual(self.counted(goal), [(15, 'Ride')])
                self.move(workout, day)
                self.assertEqual(self.counted(goal), [])
                self.assertEqual(self.recalc_days(goal), {15})

    def test_workout_moved_into_the_competition(self):
        goal = self.add_goal()
        for day, new_day in ((5, 10), (25, 20)):
            self.move(self.add_workout(self.owner, day), new_day)
            self.assertIn(new_day, self.recalc_days(goal))
        self.assertEqual(self.counted(goal), [(10, 'Ride'), (20, 'Ride')])
        self.assertEqual(self.raw_points(goal), [30, 30])

    def test_steps_moved_into_the_competition(self):
        goal = self.add_goal(count_steps_as_walks=False)
        goal_with_steps = self.add_goal(count_steps_as_walks=True)
        self.move(self.add_workout(self.owner, 5, sport_type='Steps', steps=10_000), 12)
        self.assertEqual(self.counted(goal), [])
        self.assertEqual(self.counted(goal_with_steps), [(12, 'Steps')])

    def test_workout_moved_within_the_competition(self):
        goal = self.add_goal()
        self.move(self.add_workout(self.owner, 12), 19)
        self.assertEqual(self.counted(goal), [(19, 'Ride')])
        self.assertEqual(self.recalc_days(goal), {12, 19})

    def feed_strava_ids(self, user):
        client = APIClient()
        client.force_authenticate(user)
        response = client.get(f'/api/feed/{self.competition.pk}/')
        self.assertEqual(response.status_code, 200)
        return {i['workout__user']: i['workout__strava_id'] for i in response.json()}

    def test_feed_strava_id_follows_the_strava_setting(self):
        self.add_goal()
        member = self.add_user('member@example.com')
        member.my_competitions.add(self.competition)
        self.add_workout(self.owner, 12, strava_id=9876543210)
        self.add_workout(member, 13, strava_id=9876543211)
        both = {self.owner.pk: 9876543210, member.pk: 9876543211}
        self.assertEqual(self.feed_strava_ids(member), both)

        self.owner.strava_allow_follow = False
        self.owner.save()
        self.assertEqual(self.feed_strava_ids(member), {**both, self.owner.pk: None})
        # users still get the id of their own workouts
        self.assertEqual(self.feed_strava_ids(self.owner), both)

    def test_goal_values_have_a_minimum(self):
        goal = self.add_goal()
        client = APIClient()
        client.force_authenticate(self.owner)
        for field, value, status_code in (
            ('goal', 0, 400),
            ('goal', -100, 400),
            ('goal', '0.01', 400),
            ('goal', 1, 200),
            ('min_per_workout', -1, 400),
            ('max_per_day', -1, 400),
            ('max_per_week', 0, 200),
        ):
            with self.subTest(field=field, value=value):
                response = client.patch(f'/api/goal/{goal.pk}/', {field: value})
                self.assertEqual(response.status_code, status_code)
                if status_code == 400:
                    self.assertEqual(list(response.json()), [field])
        response = client.post('/api/goal/', {'competition': self.competition.pk, 'name': 'Zero', 'metric': 'min', 'goal': 0})
        self.assertEqual(response.status_code, 400)

    def test_existing_goal_without_a_target_does_not_block_workouts(self):
        goal = self.add_goal()
        ActivityGoal.objects.filter(pk=goal.pk).update(goal=0)
        self.add_workout(self.owner, 12)
        self.assertEqual(self.raw_points(goal), [0])
